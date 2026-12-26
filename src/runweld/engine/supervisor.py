"""Run task coordinators independently of their clients and the dashboard."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
import fcntl
import json
import os
from pathlib import Path
import pwd
from queue import Empty, SimpleQueue
import re
import secrets
import selectors
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, NamedTuple

from runweld.core.inbox import redact_inbox_secret
from runweld.core.io import atomic_write_text, read_direct_bytes, sha256_text
from runweld.core.models import TaskRef, state_dir
from runweld.core.schema import utc_now, validate_owner_comment
from runweld.engine.herdr import (
    coordinator_session, deliver_coordinator_receipt, ensure_hc_running, find_hc, find_herdr, hc_status, hc_stop_terminal,
    notify_herdr,
)
from runweld.engine.status import (
    _is_note_update, active_workers_for_task, is_notice_stale, pending_run_inspection, queue_run_notice, read_run_status,
    read_run_status_record, record_run_failure, recover_waiting_notice, run_inspection, run_log_path, task_dashboard_url,
    worker_result, write_run_status,
)
from runweld.errors import RunweldError
from runweld.git_ops.verify import (
    GIT_REPO_ENV_VARS,
    dirty_paths,
    head_sha,
    require_clean_tree,
    require_on_branch,
    tracked_dirty_paths,
)
from runweld.runners import DEFAULT_REGISTRY
from runweld.runners.base import resolve_binary, terminate_process_group
from runweld.state import db
from runweld.state.notifications import (
    dismiss_task_notifications, notification_lock, notifications_dir, update_notification_if_pending,
)
from runweld.state.process import check_group_exited as _check_group_exited
from runweld.state.repos import resource_slots
from runweld.state.store import effective_task_run, executor_selection, load_state, resolve_task_ref, task_worktree_path
from runweld.workflow.build import pending_round_decision


def has_unresolved_hc_worker(task_ref: TaskRef) -> bool:
    """Return True when the task has an unresolved running hc worker reservation."""
    return any(
        a["status"] == "running" and bool(a.get("assignment_json"))
        for a in db.list_attempts(task_ref.pk)
    )


def require_hc(hc_bin: str | None = None, *, allow_autostart: bool = True) -> str:
    info = ensure_hc_running(hc_bin) if allow_autostart else hc_status(hc_bin)
    if info.get("backend") != "hc" or not info.get("server_running") or not info.get("path"):
        detail = info.get("error") or "local hc server is unavailable"
        hint = (
            "check `hc server status` and inspect the reserved attempt before resuming"
            if not allow_autostart
            else "install hc (https://herdr.dev/core/) or run `hc server start`, then rerun the command"
        )
        raise RunweldError(
            "hc-unavailable",
            f"Autonomous execution requires running local herdr-core (hc): {detail}",
            hint,
        )
    return str(info["path"])


@contextmanager
def _control(task_ref: TaskRef, *, blocking: bool = True) -> Iterator[None]:
    with (task_ref.task_dir / ".supervisor.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(read_direct_bytes(path))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data) + "\n", mode=0o600)


def _intent_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir / ".supervisor-intent.json"


def _result_path(task_ref: TaskRef, request_id: str) -> Path:
    return run_log_path(task_ref).with_name(f"run-{request_id}.json")


def _save_result(task_ref: TaskRef, request: dict[str, Any], response: dict[str, Any], *, pid: int | None = None) -> None:
    request_id = request["id"]
    st = load_state(task_ref)
    workers = [
        worker_result(task_ref, a) for a in db.list_attempts(task_ref.pk)
        if a["provider"] != "shell" and (a["id"] > request.get("after_attempt", 0) or a["id"] in request.get("pending", []))
    ]
    result = {
        **response,
        "task_uid": task_ref.full_id,
        "request_id": request_id,
        "stage": response.get("stage") or st["stage"],
        "history_revision": len(st.get("history") or []),
        "worker_results": workers,
    }
    _write(_result_path(task_ref, request_id), {"id": request_id, "pid": pid, "response": result})


def wait_for_run(task_ref: TaskRef, request_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise RunweldError("invalid-request", "expected a detached run request ID")
    while True:
        intent = _read(_intent_path(task_ref))
        saved = _read(_result_path(task_ref, request_id))
        response = saved.get("response") or {}
        current = intent.get("id") == request_id
        if saved.get("id") == request_id and response.get("outcome") not in (None, "paused") and not (
            current and intent.get("phase") == "stopping"
        ):
            return response
        if not current or intent.get("phase") == "done":
            raise RunweldError("missing-run", f"no result for request {request_id} on {task_ref.full_id}")
        time.sleep(0.5)


def _live_pid(meta: dict[str, Any]) -> int | None:
    pid, token = meta.get("pid"), meta.get("token")
    return pid if isinstance(pid, int) and token and db.pid_matches(pid, token) else None


def _live_supervisor(task_ref: TaskRef) -> int | None:
    return _live_pid(_read(task_ref.task_dir / ".supervisor.json"))


def _base_result(task_ref: TaskRef, *, detach: bool, pid: int | None = None) -> dict[str, Any]:
    st = load_state(task_ref)
    return {
        "task_uid": task_ref.full_id,
        "task_id": task_ref.task_id,
        "stage": st["stage"],
        "status": st["status"],
        "pid": pid,
        "log_path": str(run_log_path(task_ref)),
        "detached": detach,
        "backend": "hc",
        "dashboard_url": task_dashboard_url(task_ref),
        "active_workers": active_workers_for_task(task_ref),
    }


# Load the same checkout or installed release even when the caller is in another worktree.
_PYTHON_ENTRY = [
    sys.executable, "-B", "-c",
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from runweld.engine.supervisor import _main; _main()",
    str(Path(__file__).resolve().parents[2]),
]


def _daemon_record() -> Path:
    return state_dir() / "run-daemon.json"


_DISPATCH_DRAIN_SECONDS = 10.0
_DAEMON_ACTIVE_POLL_SECONDS = 0.25
_DAEMON_IDLE_SWEEP_SECONDS = 3.0
_MESSAGE_LIMIT = 1024 * 1024
_UNSTARTED_DISPATCH = "daemon paused before launch"
_PRELAUNCH_FAILURE = "worker failed before launch"
_DAEMON_BINARIES = {"RUNWELD_HC_BIN": find_hc, "RUNWELD_HERDR_BIN": find_herdr}


@contextmanager
def _dispatch_control(*, shared: bool) -> Iterator[None]:
    with (state_dir() / "run-daemon-dispatch.lock").open("a") as lock:
        if shared:
            fcntl.flock(lock, fcntl.LOCK_SH)
        else:
            deadline = time.monotonic() + _DISPATCH_DRAIN_SECONDS
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RunweldError("daemon-stop-timeout", "A dispatch did not release the daemon launch lock",
                                           "inspect the active run and retry runweld daemon stop") from None
                    time.sleep(0.05)
        yield


class DaemonPaused(asyncio.CancelledError):
    """A driver reached a new dispatch boundary while coordination was paused."""


def defer_unstarted_dispatch(attempt_id: int) -> None:
    with db.transaction() as conn:
        changed = conn.execute(
            """UPDATE task_attempts SET status = 'stopped', ended_at = ?, error = ?,
                   worker_pid = NULL, worker_pgid = NULL, worker_start_token = ''
               WHERE id = ? AND status = 'running' AND (worker_pid IS NULL OR worker_pid = ?)""",
            (utc_now(), _UNSTARTED_DISPATCH, attempt_id, os.getpid()),
        )
        if changed.rowcount:
            resource_slots.release_in_tx(conn, attempt_id, defer=True)


@contextmanager
def retire_on_prelaunch_error(attempt_id: int) -> Iterator[None]:
    try:
        yield
    except Exception:
        with db.transaction() as conn:
            if resource_slots.release_in_tx(conn, attempt_id, unlaunched=True):
                conn.execute(
                    "UPDATE task_attempts SET status = 'stopped', ended_at = ?, error = ? "
                    "WHERE id = ? AND status = 'running'",
                    (utc_now(), _PRELAUNCH_FAILURE, attempt_id),
                )
        raise


def is_unstarted_dispatch(attempt: dict[str, Any]) -> bool:
    return attempt["status"] == "stopped" and attempt.get("error") in (_UNSTARTED_DISPATCH, _PRELAUNCH_FAILURE)


def recover_unlaunched_agents(task_pk: int) -> None:
    for ticket in resource_slots.tickets(task_pk):
        if (
            ticket["kind"] == "agents" and ticket["attempt_id"] is not None and not ticket["launch_started"]
            and not db.pid_matches(ticket["owner_pid"], ticket["owner_start_token"])
        ):
            _settle_unlaunched_agent(ticket["attempt_id"])


def _settle_unlaunched_agent(attempt_id: int) -> None:
    with db.transaction() as conn:
        changed = conn.execute(
            "UPDATE task_attempts SET error = ? WHERE id = ? AND status = 'stopped' AND error = 'stopped by user'",
            (_UNSTARTED_DISPATCH, attempt_id),
        )
        if changed.rowcount:
            resource_slots.release_in_tx(conn, attempt_id)
        else:
            defer_unstarted_dispatch(attempt_id)


def _owns_intent(task_ref: TaskRef, intent: dict[str, Any]) -> bool:
    return (intent.get("task_pk", task_ref.pk) == task_ref.pk
            and intent.get("project") == task_ref.project.key and intent.get("task_id") == task_ref.task_id)


@contextmanager
def dispatch_permit(task_ref: TaskRef) -> Iterator[None]:
    with _dispatch_control(shared=True):
        daemon = _read(_daemon_record())
        intent = _read(_intent_path(task_ref))
        if (not daemon.get("accepting", True) or _live_pid(daemon) is None or intent.get("phase") != "running"
                or not _owns_intent(task_ref, intent) or intent.get("id") != os.environ.get("RUNWELD_SUPERVISOR_REQUEST")):
            raise DaemonPaused
        yield


@contextmanager
def report_dispatch_permit() -> Iterator[None]:
    with _dispatch_control(shared=True):
        daemon = _read(_daemon_record())
        if not daemon.get("accepting", True) or _live_pid(daemon) is None:
            raise DaemonPaused
        yield


def daemon_status() -> dict[str, Any]:
    pid = _live_pid(_read(_daemon_record()))
    inbox_summary: dict[str, int] = {
        "total": 0,
        "pending": 0,
        "due": 0,
        "delivered": 0,
        "paused": 0,
        "failed": 0,
    }
    if db.db_path().is_file():
        with suppress(OSError, RunweldError, ValueError):
            inbox_summary = db.summarize_inbox_outbox()
    return {
        "running": pid is not None,
        "pid": pid,
        "log_path": str(state_dir() / "run-daemon.log"),
        "inbox": inbox_summary,
    }


def pending_notifications() -> list[dict[str, Any]]:
    pending = []
    for task_ref, _status in db.list_task_refs(statuses=("active",)):
        directory = notifications_dir(task_ref)
        if not directory.is_dir():
            continue
        st: dict[str, Any] | None = None
        intent: dict[str, Any] | None = None
        for path in directory.glob("*.json"):
            notice = _read(path)
            if not notice or notice.get("delivered") or "coordinator" in notice:
                continue
            if st is None:
                st = load_state(task_ref)
                intent = _read(_intent_path(task_ref))
            if is_notice_stale(task_ref, st, notice, intent=intent):
                continue
            pending.append({k: notice[k] for k in ("task_uid", "outcome", "cause", "next_action")})
    return pending


def pending_coordinator_deliveries() -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for task_ref, _status in db.list_task_refs(statuses=("active",)):
        directory = notifications_dir(task_ref)
        if not directory.is_dir():
            continue
        st: dict[str, Any] | None = None
        intent: dict[str, Any] | None = None
        for path in sorted(directory.glob("*.json")):
            notice = _read(path)
            if not notice or notice.get("delivered") or "coordinator" not in notice:
                continue
            if st is None:
                st = load_state(task_ref)
                intent = _read(_intent_path(task_ref))
            req_id = str(notice.get("request_id") or path.stem)
            saved = _read(_result_path(task_ref, req_id))
            receipt = saved.get("response") if isinstance(saved.get("response"), dict) else {}
            if _coordinator_supersede_reason(st, intent or {}, req_id, saved, receipt) != (None, False):
                continue
            coord = notice.get("coordinator") if isinstance(notice.get("coordinator"), dict) else {}
            raw_addr = coord.get("address")
            address = re.sub(r"[\r\n\s]+", "", str(raw_addr or ""))[:40] if isinstance(raw_addr, str) else ""
            raw_app = coord.get("app")
            app = re.sub(r"[\r\n\s]+", "", str(raw_app or ""))[:40] if isinstance(raw_app, str) else ""
            raw_tries = notice.get("tries", 0)
            tries = raw_tries if isinstance(raw_tries, int) and not isinstance(raw_tries, bool) and raw_tries >= 0 else 0
            raw_next_at = notice.get("next_at", 0)
            next_at = (
                raw_next_at
                if isinstance(raw_next_at, (int, float)) and not isinstance(raw_next_at, bool) and raw_next_at >= 0
                else 0
            )
            next_action = redact_inbox_secret(str(notice.get("next_action") or "")).strip()
            pending.append({
                "task_uid": str(notice.get("task_uid") or task_ref.full_id),
                "request_id": req_id,
                "address": address,
                "app": app,
                "tries": tries,
                "next_at": next_at,
                "next_action": next_action,
            })
    return pending


def _runtime_env() -> dict[str, str]:
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    py_dir = str(Path(sys.executable).parent)
    raw_paths = (
        str(home / ".local/bin"),
        str(home / ".cargo/bin"),
        py_dir,
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.defpath,
    )
    paths = list(dict.fromkeys(p for p in raw_paths if p))
    return {"HOME": str(home), "PATH": os.pathsep.join(paths), "RUNWELD_STATE_DIR": str(state_dir())}


def _is_executable_path(path: object) -> bool:
    return isinstance(path, str) and os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _save_daemon_binaries() -> None:
    path = state_dir() / "run-daemon-binaries.json"
    saved = _read(path)
    pins = {}
    for key in _DAEMON_BINARIES:
        for binary in (os.environ.get(key), saved.get(key)):
            if _is_executable_path(binary):
                pins[key] = binary
                break
    if pins:
        _write(path, pins)


def start_daemon() -> dict[str, Any]:
    status = daemon_status()
    if status["running"]:
        return status
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    env = _runtime_env()
    pinned = _read(root / "run-daemon-binaries.json")
    for key, resolve in _DAEMON_BINARIES.items():
        explicit = os.environ.get(key)
        binary = (resolve(explicit) or explicit) if explicit else (
            (resolve(pinned[key]) if pinned.get(key) else None) or resolve()
        )
        if binary:
            env[key] = str(Path(binary).expanduser().absolute())
    with Path(status["log_path"]).open("ab") as log:
        proc = subprocess.Popen(
            [*_PYTHON_ENTRY, "daemon"], cwd=root, stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, start_new_session=True, env=env,
        )
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        proc.poll()
        status = daemon_status()
        if status["running"]:
            return status
        time.sleep(0.05)
    raise RunweldError("daemon-start-failed", "The Runweld daemon did not start", f"inspect {status['log_path']}")


def stop_daemon() -> dict[str, Any]:
    if not state_dir().is_dir():
        return daemon_status()
    with _dispatch_control(shared=False):
        meta = _read(_daemon_record())
        pid = _live_pid(meta)
        if pid is not None:
            _write(_daemon_record(), {**meta, "accepting": False})
            if db.pid_matches(pid, meta["token"]):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
    if pid is not None:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and daemon_status()["pid"] == pid:
            time.sleep(0.05)
    return daemon_status()


def _encode_message(data: dict[str, Any]) -> bytes:
    return json.dumps(data).encode() + b"\n"


def _send(sock: socket.socket, data: dict[str, Any]) -> None:
    sock.sendall(_encode_message(data))


def _receive(sock: socket.socket) -> dict[str, Any]:
    with sock.makefile("rb") as handle:
        raw = handle.readline(_MESSAGE_LIMIT)
    data = json.loads(raw)
    if not isinstance(data, dict) or not raw.endswith(b"\n"):
        raise ValueError("Invalid supervisor message")
    return data


def _validate_commented_grant(comment: str, *, grant_round: bool, prep: bool, message: str | None) -> None:
    if grant_round is not True:
        raise RunweldError("owner-comment-requires-grant", "--owner-comment requires --grant-round")
    if prep or message is not None:
        raise RunweldError("invalid-owner-comment", "--owner-comment cannot be combined with --prep/--message")
    validate_owner_comment(comment)


def _submit(task_ref: TaskRef, request: dict[str, Any], forwarded: dict[tuple[int, str], dict[str, str]]) -> dict[str, Any]:
    with _control(task_ref, blocking=False):
        current = _read(_intent_path(task_ref))
        pid = _live_supervisor(task_ref)
        response = _read(_result_path(task_ref, current["id"])).get("response") if current else None
        result_received = response and response.get("outcome") != "paused"
        if current.get("phase") == "stopping" or (not result_received and (
            pid is not None or current.get("phase") in ("queued", "running")
        )):
            return {
                **_base_result(task_ref, detach=False, pid=pid),
                "ok": False, "outcome": "already_running", "state": "running",
                "error": f"task `{task_ref.task_id}` already has a pending or active run",
            }
        env = request.pop("env")
        if not re.fullmatch(r"[0-9a-f]{32}", request["id"]):
            raise ValueError("Invalid supervisor request identity")
        commented_grant = {}
        if "owner_comment" in request:
            _validate_commented_grant(request["owner_comment"], grant_round=request.get("grant_round"),
                                      prep=request.get("prep"), message=request.get("message"))
            decision = pending_round_decision(task_ref, load_state(task_ref))
            if request.get("round_decision") != decision:
                raise RunweldError("round-limit-stale", "the round-limit decision changed before submission")
            commented_grant = {"owner_comment": request["owner_comment"], "round_decision": decision}
        binaries = {
            key: binary for key, field in (("RUNWELD_HC_BIN", "hc_bin"), ("RUNWELD_HERDR_BIN", "herdr_bin"))
            if (binary := request.get(field)) != os.environ.get(key) and _is_executable_path(binary)
        }
        if binaries:
            os.environ.update(binaries)
            _save_daemon_binaries()
        options = {
            k: request.get(k)
            for k in (
                "id",
                "runner_bins",
                "max_parallel",
                "hc_bin",
                "grant_round",
                "clear_blocker",
                "prep",
                "message",
                "baseline_only",
            )
        }
        if commented_grant:
            # Older daemons recover queued intents using only the bare-grant flag.
            options["grant_round"] = False
        attempts = db.list_attempts(task_ref.pk)
        options["after_attempt"] = attempts[-1]["id"] if attempts else 0
        options["pending"] = [a["id"] for a in attempts if a["status"] in ("running", "done") and not a["applied_at"]]
        _write(_intent_path(task_ref), {**options, **commented_grant, "project": task_ref.project.key, "task_id": task_ref.task_id,
                                      "task_pk": task_ref.pk, "phase": "queued", "starts": 0})
        forwarded[task_ref.pk, request["id"]] = env
        with suppress(OSError):
            dismiss_task_notifications(
                task_ref, include_coordinator=True, exclude_request_id=request["id"], reason="superseded_request",
            )
        return {"ok": True}


def _confirmed_worker(task_ref: TaskRef, pid: int) -> bool:
    lease = db.get_task_lease(task_ref.pk)
    if not lease or lease["owner_pid"] != pid or not db.attempt_process_alive(lease):
        return False
    return any(
        a["status"] == "running" and a.get("worker_start_token") and db.pid_matches(a["worker_pid"], a["worker_start_token"])
        for a in db.list_attempts(task_ref.pk)
    )


def run_supervised(
    task_ref: TaskRef,
    *,
    detach: bool = False,
    max_parallel: int = 3,
    runner_bins: dict[str, str] | None = None,
    grant_round: bool = False,
    owner_comment: str | None = None,
    clear_blocker: bool = False,
    prep: bool = False,
    message: str | None = None,
    baseline_only: bool = False,
    wait_seconds: float = 12.0,
    hc_bin: str | None = None,
) -> dict[str, Any]:
    from runweld.engine.status import classify_task_status

    st = load_state(task_ref)
    commented_grant = {}
    if owner_comment is not None:
        _validate_commented_grant(owner_comment, grant_round=grant_round, prep=prep, message=message)
        commented_grant = {"owner_comment": owner_comment, "round_decision": pending_round_decision(task_ref, st)}
    if st["status"] != "active":
        return {
            **_base_result(task_ref, detach=False),
            "ok": False, "outcome": st["status"], "error": f"task is `{st['status']}`",
        }
    if baseline_only and st["stage"] not in ("plan", "spec"):
        raise RunweldError(
            "invalid-baseline-stage",
            f"baseline preflight can only run in stage `plan` (current stage: `{st['stage']}`)",
            f"inspect `runweld next {task_ref.task_id}` for the current stage",
        )
    prep_message = message.strip() if isinstance(message, str) and message.strip() else None
    if (prep or prep_message) and st["stage"] not in ("clarify", "prototype", "plan", "spec"):
        raise RunweldError(
            "invalid-prep-stage",
            f"--prep/--message is only valid during preparation stages (current stage: `{st['stage']}`)",
            f"run `runweld run {task_ref.task_id}` without --prep/--message or inspect `runweld next {task_ref.task_id}`",
        )
    needs_hc = (
        st["stage"] in ("spec", "plan", "build", "review", "judge")
        or (st["stage"] in ("clarify", "prototype") and bool(prep or prep_message))
    )
    if needs_hc:
        run_cfg, _, _ = effective_task_run(task_ref.task_dir, st)
        needs_hc = executor_selection(st, run_cfg)["state"] == "selected"
        if baseline_only and needs_hc:
            from runweld.workflow.baseline import evaluate_task_baseline

            bl_eval = evaluate_task_baseline(st, run_cfg, probe_tools=True)
            needs_hc = any(
                s["needs_run"] and s["executor"] == "verifier" for s in bl_eval.get("steps") or []
            )
    host = (
        require_hc(hc_bin, allow_autostart=not has_unresolved_hc_worker(task_ref))
        if needs_hc
        else find_hc(hc_bin)
    )
    notifier = find_herdr()
    binaries = dict(runner_bins or {})
    for name in DEFAULT_REGISTRY.list_names():
        runner = DEFAULT_REGISTRY.get(name)
        if name not in binaries and runner and (binary := resolve_binary(runner.binary)):
            binaries[name] = str(Path(binary).absolute())
    start_daemon()
    control = _read(_daemon_record())
    if commented_grant and control.get("owner_comment") is not True:
        raise RunweldError("daemon-owner-comment-unsupported", "the running daemon does not support --owner-comment",
                           "restart the Runweld daemon with the current version")
    request_id = secrets.token_hex(16)
    request = {
        "id": request_id, "project": task_ref.project.key, "task_id": task_ref.task_id,
        "runner_bins": binaries, "max_parallel": max_parallel,
        "hc_bin": str(Path(host).absolute()) if host else None,
        "herdr_bin": str(Path(notifier).absolute()) if notifier else None,
        "grant_round": grant_round, "clear_blocker": clear_blocker,
        "prep": bool(prep), "message": prep_message, "baseline_only": bool(baseline_only),
        "env": dict(os.environ),
        **commented_grant,
    }
    payload = _encode_message({"token": control.get("auth"), "request": request})
    if commented_grant and len(payload) > _MESSAGE_LIMIT:
        raise RunweldError("daemon-request-too-large", "the request with --owner-comment exceeds the daemon message limit")
    outcome = "start_unconfirmed"
    error = "Run acknowledgement timed out. Check task status before resubmitting."
    pid = None
    try:
        with socket.create_connection(("127.0.0.1", control["port"]), timeout=5) as sock:
            sock.sendall(payload)
            ack = _receive(sock)
        if not ack["ok"]:
            return ack
    except (OSError, ValueError, KeyError):
        if _read(_intent_path(task_ref)).get("id") != request_id:
            display = classify_task_status(task_ref, load_state(task_ref))
            return {**_base_result(task_ref, detach=False), "ok": False, "outcome": outcome,
                    "state": display["state"], "error": "Run submission could not be confirmed. Check task status."}

    deadline = time.monotonic() + max(0.0, wait_seconds)
    try:
        while True:
            current = _read(_intent_path(task_ref))
            result = _read(_result_path(task_ref, request_id))
            pid = result.get("pid") or _live_supervisor(task_ref)
            if result.get("id") == request_id and current.get("phase") != "stopping":
                response = dict(result["response"])
                finished_detached = detach and response["ok"] and response.get("checkpoint") != "executor-selection"
                if finished_detached:
                    response["outcome"] = "finished_immediately"
                return {**_base_result(task_ref, detach=finished_detached, pid=pid), **response}
            if current.get("id") != request_id:
                break
            started = detach and pid is not None and _confirmed_worker(task_ref, pid)
            queued = detach and current.get("phase") == "running" and resource_slots.request_is_queued(
                task_ref.pk, request_id,
            )
            if started or queued:
                delivery = "wait"
                with suppress(OSError, RunweldError, ValueError, KeyError):
                    session = coordinator_session(host, os.environ.get("HC_TERMINAL_ID", ""), submitting=True) if host else None
                    if session:
                        with notification_lock(task_ref):
                            _write(notifications_dir(task_ref) / f"{request_id}.json", {
                                "task_uid": task_ref.full_id, "request_id": request_id, "coordinator": session,
                                "outcome": "pending", "cause": "Waiting for coordinator delivery",
                                "next_action": f"runweld task status {task_ref.task_id} --wait {request_id} --json",
                                "delivered": False,
                            })
                        delivery = "hc"
                return {
                    **_base_result(task_ref, detach=True, pid=pid), "ok": True,
                    "outcome": "started" if started else "queued", "state": "running" if started else "queued",
                    "request_id": request_id, "delivery": delivery,
                }
            if detach and time.monotonic() >= deadline:
                break
            if not daemon_status()["running"]:
                error = "The run daemon exited. Restart it to reconcile the task."
                break
            time.sleep(0.075)
    except KeyboardInterrupt:
        outcome, error = "client_disconnected", "Client disconnected. The run daemon still owns the request."

    display = classify_task_status(task_ref, load_state(task_ref))
    return {
        **_base_result(task_ref, detach=False, pid=pid), "ok": False, "outcome": outcome,
        "state": display["state"], "error": error, "next_action": display["next_action"],
    }


def wake_final_report_daemon(
    task_ref: TaskRef,
    *,
    generation_id: str = "",
    runner_bins: dict[str, str] | None = None,
    hc_bin: str | None = None,
) -> bool:
    """Start or wake the execution daemon to reconcile a pending final report without waiting.

    Never raises or blocks closure on reporting/daemon failures.
    """
    if os.environ.get("RUNWELD_DISABLE_FINAL_REPORT_WAKE") == "1":
        return False
    binaries = dict(runner_bins or {})
    for name in DEFAULT_REGISTRY.list_names():
        runner = DEFAULT_REGISTRY.get(name)
        if name not in binaries and runner and (binary := resolve_binary(runner.binary)):
            binaries[name] = str(Path(binary).absolute())
    host = find_hc(hc_bin)
    hc_path = str(Path(host).absolute()) if host else None
    with suppress(OSError):
        _write(
            task_ref.task_dir / ".final-report-hints.json",
            {"runner_bins": binaries, "hc_bin": hc_path},
        )
    try:
        start_daemon()
    except (OSError, RunweldError) as exc:
        if generation_id:
            with suppress(Exception):
                from runweld.engine.final_report import _fail_report
                from runweld.workflow.final_report import task_forbidden_roots

                st = load_state(task_ref)
                _fail_report(
                    task_ref,
                    generation_id,
                    f"Could not start Runweld daemon: {exc}",
                    forbidden_roots=task_forbidden_roots(task_ref, st),
                )
        return False

    control = _read(_daemon_record())
    port = control.get("port")
    auth = control.get("auth")
    if not port or not auth:
        return False
    payload = {
        "project": task_ref.project.key,
        "task_id": task_ref.task_id,
        "generation_id": generation_id,
        "runner_bins": binaries,
        "hc_bin": hc_path,
        "env": dict(os.environ),
    }
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=2.0) as sock:
            _send(sock, {"token": auth, "final_report": payload})
            _receive(sock)
        return True
    except (OSError, ValueError, KeyError):
        return False


_INBOX_WAKE_EVENT = threading.Event()
_DAEMON_WAKE_CALLBACK: Callable[[], None] | None = None


def wake_inbox_daemon() -> bool:
    """Non-blockingly wake (or detached-start) the execution daemon to drain due Inbox outbox rows.

    Never raises and never blocks local CLI commands or autonomous execution.
    """
    if os.environ.get("RUNWELD_DISABLE_INBOX_WAKE") == "1":
        return False
    try:
        control = _read(_daemon_record())
        live_pid = _live_pid(control)
        if live_pid == os.getpid():
            _INBOX_WAKE_EVENT.set()
            wake_cb = _DAEMON_WAKE_CALLBACK
            if wake_cb is not None:
                wake_cb()
            return True
        port = control.get("port")
        auth = control.get("auth")
        if live_pid is not None and port and auth:
            try:
                with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5) as sock:
                    sock.settimeout(0.5)
                    _send(sock, {"token": auth, "inbox_wake": True})
                    _receive(sock)
                return True
            except (OSError, ValueError, KeyError):
                pass

        root = state_dir()
        root.mkdir(parents=True, exist_ok=True)
        env = _runtime_env()
        pinned = _read(root / "run-daemon-binaries.json")
        for key, resolve in _DAEMON_BINARIES.items():
            explicit = os.environ.get(key)
            binary = (resolve(explicit) or explicit) if explicit else (
                (resolve(pinned[key]) if pinned.get(key) else None) or resolve()
            )
            if binary:
                env[key] = str(Path(binary).expanduser().absolute())
        log_path = root / "run-daemon.log"
        with log_path.open("ab") as log:
            subprocess.Popen(
                [*_PYTHON_ENTRY, "daemon"],
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                env=env,
            )
        return True
    except Exception:
        return False


def launch_detached_run(
    task_ref: TaskRef,
    *,
    via: str = "auto",
    max_parallel: int = 3,
    runner_bins: dict[str, str] | None = None,
    grant_round: bool = False,
    clear_blocker: bool = False,
    prep: bool = False,
    message: str | None = None,
    baseline_only: bool = False,
    wait_seconds: float = 8.0,
    hc_bin: str | None = None,
    herdr_bin: str | None = None,
) -> dict[str, Any]:
    if via not in ("auto", "hc", None):
        raise RunweldError("bad-via", f"unsupported execution backend {via!r}", "start local herdr-core with `hc server start`")
    return run_supervised(
        task_ref, detach=True, max_parallel=max_parallel, runner_bins=runner_bins,
        grant_round=grant_round, clear_blocker=clear_blocker, prep=prep, message=message,
        baseline_only=baseline_only, wait_seconds=wait_seconds, hc_bin=hc_bin,
    )


def stop_supervised(task_ref: TaskRef) -> dict[str, Any]:
    with _control(task_ref):
        return _stop_locked(task_ref)


def _stop_locked(task_ref: TaskRef) -> dict[str, Any]:
    intent = _read(_intent_path(task_ref))
    requested = intent.get("phase") in ("queued", "running", "stopping")
    if requested:
        _write(_intent_path(task_ref), {**intent, "phase": "stopping"})
    pid = _live_supervisor(task_ref)
    st = load_state(task_ref)
    previous = read_run_status(task_ref, state=st)
    previous_record = read_run_status_record(task_ref)
    lease = db.get_task_lease(task_ref.pk)
    dead_lease = lease if lease and not db.attempt_process_alive(lease) else None
    inspection = pending_run_inspection(task_ref, st, previous_record, db.list_attempts(task_ref.pk), dead_lease)
    resource_slots.withdraw(task_ref.pk, request_id=intent.get("id") if requested else "")
    if inspection and inspection != previous_record.get("inspection") and (dead_lease or inspection["legacy_attempt_ids"]):
        write_run_status(task_ref, {**previous, "inspection": inspection}, state=st)
    terminals = _request_worker_stops(task_ref)
    if pid is not None and (lease is None or lease["owner_pid"] != pid) and _live_supervisor(task_ref) == pid:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    result = db.stop_task_processes(task_ref.pk, on_herdr_stop=hc_stop_terminal)
    terminals.update(_request_worker_stops(task_ref))
    deadline = time.monotonic() + 2
    while True:
        pending = {p for path in terminals if (p := _live_pid(_read(path))) is not None}
        if (driver := _live_supervisor(task_ref)) is not None:
            pending.add(driver)
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    result["still_alive"] = sorted(set(result["still_alive"]) | pending)
    resource_slots.withdraw(task_ref.pk, request_id=intent.get("id") if requested else "")
    if result["still_alive"]:
        record_run_failure(task_ref, previous.get("step") or st["stage"],
                           f"Stop is pending for process(es) {result['still_alive']}",
                           next_action=f"runweld stop {task_ref.task_id}", state=st)
    elif requested or terminals or pid is not None or result["stopped"] or previous.get("outcome") == "running":
        final_st = load_state(task_ref)
        stop_state = final_st if final_st["stage"] == st["stage"] else st
        inspection = run_inspection(
            task_ref, stop_state, {**previous_record, "outcome": "stopped", "inspection": inspection},
        )
        write_run_status(task_ref, {
            "outcome": "stopped", "step": previous.get("step") or st["stage"], "inspection": inspection,
        }, state=stop_state)
        result["stopped"] = True
        if requested:
            _save_result(task_ref, intent, {
                "ok": False, "outcome": "stopped", "state": "idle", "reason": "Stopped by user",
            })
            _write(_intent_path(task_ref), {**intent, "phase": "done"})
        with suppress(OSError):
            dismiss_task_notifications(task_ref, include_coordinator=False, reason="run_stopped")
            if requested:
                dismiss_task_notifications(
                    task_ref, include_coordinator=True, exclude_request_id=intent.get("id"), reason="run_stopped",
                )
        from runweld.engine.task_terminal import append_task_timeline, close_task_terminal

        append_task_timeline(
            task_ref,
            {"kind": "run.stopped", "stage": stop_state["stage"], "state": "idle", "msg": "Stopped by user"},
        )
        with suppress(Exception):
            close_task_terminal(task_ref, final_state="idle", final_msg="Stopped by user")
    return result


def _request_worker_stops(task_ref: TaskRef) -> set[Path]:
    held = {row["attempt_id"] for row in resource_slots.tickets(task_ref.pk)}
    attempts = [a for a in db.list_attempts(task_ref.pk)
                if (a["status"] == "running" or a["id"] in held) and a.get("assignment_json")]
    if not attempts:
        return set()
    from runweld.engine.worker import request_worker_stop, worker_result_path

    return {worker_result_path(task_ref, a["id"]).with_name("ready.json") for a in attempts
            if request_worker_stop(task_ref, a["id"])}


def _launch_driver(task_ref: TaskRef, st: dict[str, Any], intent: dict[str, Any], env: dict[str, str]) -> subprocess.Popen[bytes]:
    env = {**env, "RUNWELD_STATE_DIR": str(state_dir()), "RUNWELD_SUPERVISOR_REQUEST": intent["id"]}
    env.pop("RUNWELD_HERDR_TERMINAL", None)
    for git_var in GIT_REPO_ENV_VARS:
        env.pop(git_var, None)
    if intent.get("hc_bin"):
        env["RUNWELD_HC_BIN"] = intent["hc_bin"]
    log_path = run_log_path(task_ref)
    log_path.parent.mkdir(exist_ok=True)
    tree = task_worktree_path(task_ref, st)
    parent, child = socket.socketpair()
    with parent, child, log_path.open("ab") as log:
        proc = subprocess.Popen(
            [*_PYTHON_ENTRY, "run", str(child.fileno())], cwd=tree if tree.is_dir() else task_ref.project.checkout,
            env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(child.fileno(),), start_new_session=True,
        )
        token = db.process_start_token(proc.pid)
        if not token:
            raise RunweldError("supervisor-start-failed", "The Engine driver could not be identified")
        _write(task_ref.task_dir / ".supervisor.json", {"pid": proc.pid, "token": token})
        _send(parent, intent)
    return proc


def _recovery_progress(task_ref: TaskRef, st: dict[str, Any]) -> str:
    from runweld.engine.recovery import recovery_checks_path
    from runweld.engine.worker import worker_result_path

    def _recovery_check_digest(attempt_id: int) -> str:
        path = recovery_checks_path(task_ref, attempt_id)
        try:
            return sha256_text(read_direct_bytes(path).decode("utf-8", "replace"))
        except OSError:
            return ""

    attempts = [
        [a["id"], a["status"], a.get("applied_at"), a.get("worker_pid"),
         bool(a.get("assignment_json")) and worker_result_path(task_ref, a["id"]).is_file(),
         _recovery_check_digest(a["id"]) if a.get("assignment_json") else ""]
        for a in db.list_attempts(task_ref.pk)
    ]
    return sha256_text(json.dumps([st["stage"], (st.get("alloc") or {}).get("setup_done"), attempts]))


class _RecoveryHosts:
    def __init__(self, on_probe_done: Callable[[], None] | None = None) -> None:
        self._needed: dict[str | None, None] = {}
        self._readings: dict[str | None, tuple[float, bool]] = {}
        self._results: SimpleQueue[tuple[str | None, bool]] = SimpleQueue()
        self._thread: threading.Thread | None = None
        self._on_probe_done = on_probe_done

    def active(self) -> bool:
        return bool(
            self._needed
            or self._readings
            or (self._thread is not None and self._thread.is_alive())
            or not self._results.empty()
        )

    def ready(self, hc_bin: str | None) -> bool:
        key = hc_bin or os.environ.get("RUNWELD_HC_BIN")
        self._needed[key] = None
        expires, available = self._readings.get(key, (0, False))
        return available and time.monotonic() < expires

    def _probe(self, hc_bin: str | None) -> None:
        available = False
        try:
            available = hc_status(hc_bin)["server_running"]
        finally:
            self._results.put((hc_bin, available))
            if self._on_probe_done is not None:
                self._on_probe_done()

    def refresh(self) -> None:
        busy = self._thread is not None and self._thread.is_alive()
        now = time.monotonic()
        with suppress(Empty):
            key, available = self._results.get_nowait()
            self._readings[key] = (now + (5 if available else 1), available)
        needed, self._needed = self._needed, {}
        self._readings = {key: value for key, value in self._readings.items() if key in needed}
        if not needed or busy:
            return
        key = min(needed, key=lambda key: self._readings.get(key, (0, False))[0])
        if self._readings.get(key, (0, False))[0] <= now:
            self._thread = threading.Thread(target=self._probe, args=(key,), daemon=True)
            self._thread.start()


def _recovery_host_ready(
    task_pk: int, request_id: str, hc_bin: str | None, hosts: _RecoveryHosts,
) -> bool:
    if not any(ticket["request_id"] == request_id and ticket["kind"] == "agents"
               for ticket in resource_slots.tickets(task_pk)):
        return True
    return hosts.ready(hc_bin)


def _drop_forwarded(forwarded: dict[tuple[int, str], dict[str, str]], task_pk: int) -> None:
    for key in [k for k in forwarded if k[0] == task_pk]:
        forwarded.pop(key, None)


def _reconcile(
    task_ref: TaskRef, forwarded: dict[tuple[int, str], dict[str, str]],
    children: dict[int, subprocess.Popen[bytes]], hosts: _RecoveryHosts,
) -> bool:
    intent_path = _intent_path(task_ref)
    if not intent_path.is_file():
        _drop_forwarded(forwarded, task_ref.pk)
        return False
    preview = _read(intent_path)
    if preview.get("phase") not in ("queued", "running") or not _owns_intent(task_ref, preview):
        _drop_forwarded(forwarded, task_ref.pk)
        return False
    with _control(task_ref, blocking=False):
        intent = _read(intent_path)
        phase = intent.get("phase")
        if phase not in ("queued", "running") or not _owns_intent(task_ref, intent):
            _drop_forwarded(forwarded, task_ref.pk)
            return False
        result_path = _result_path(task_ref, intent["id"])
        saved = _read(result_path)
        paused = saved.get("id") == intent["id"] and (saved.get("response") or {}).get("outcome") == "paused"
        # The receipt ends this request even when later task history supersedes its display status.
        runtime = read_run_status_record(task_ref)
        outcome = runtime.get("outcome") if runtime.get("request_id") == intent["id"] else None
        if outcome == "waiting_human":
            recover_waiting_notice(task_ref, runtime)
        if saved.get("id") == intent["id"] and not paused:
            _drop_forwarded(forwarded, task_ref.pk)
            _write(intent_path, {**intent, "phase": "done"})
            return False
        if _live_supervisor(task_ref) is not None:
            return True
        st = load_state(task_ref)
        paused_driver = paused or (outcome == "paused" and runtime.get("pid") == _read(task_ref.task_dir / ".supervisor.json").get("pid"))
        progress = _recovery_progress(task_ref, st)
        faults = intent.get("faults", 0) + 1 if intent.get("progress") == progress and not paused_driver else 0
        if st["status"] != "active" or outcome in ("failed", "waiting_human", "stopped"):
            from runweld.engine.status import classify_task_status

            view = classify_task_status(task_ref, st)
            result = {"ok": outcome == "waiting_human" or st["status"] in ("merged", "completed"),
                      "outcome": outcome or st["status"], "state": view["state"], "reason": view["reason"],
                      "error": view.get("error"), "checkpoint": view["checkpoint"], "next_action": view["next_action"]}
        elif faults <= 1:
            restarting = intent["starts"] > 0
            if restarting and not _recovery_host_ready(task_ref.pk, intent["id"], intent.get("hc_bin"), hosts):
                return True
            if restarting and not paused_driver:
                queue_run_notice(task_ref, "recovering", "The Engine driver exited. Reconciling saved and live work.",
                                 f"runweld task status {task_ref.task_id}", request_id=intent["id"])
            updated = {**intent, "phase": "running", "starts": intent["starts"] + 1, "progress": progress, "faults": faults}
            try:
                with _dispatch_control(shared=True):
                    if not _read(_daemon_record()).get("accepting", True):
                        return True
                    if paused:
                        result_path.unlink(missing_ok=True)
                    _write(intent_path, updated)
                    if restarting:
                        updated = {**updated, "grant_round": False, "clear_blocker": False}
                    env = forwarded.pop((task_ref.pk, intent["id"]), None) or _runtime_env()
                    child = _launch_driver(task_ref, st, updated, env)
            except (OSError, RunweldError) as exc:
                failure = record_run_failure(task_ref, st["stage"], str(exc), state=st, workers_started=0)
                result = {"ok": False, "outcome": "failed", "state": "blocked", **failure}
            else:
                children[child.pid] = child
                return True
        else:
            failure = record_run_failure(
                task_ref, st["stage"], "The Engine driver repeatedly exited without recovery progress", state=st,
            )
            result = {"ok": False, "outcome": "failed", "state": "blocked", **failure}
        _save_result(task_ref, intent, result)
        _drop_forwarded(forwarded, task_ref.pk)
        _write(intent_path, {**intent, "phase": "done"})
        return False


def _coordinator_supersede_reason(
    st: dict[str, Any],
    intent: dict[str, Any],
    req_id: str,
    saved: dict[str, Any],
    receipt: dict[str, Any],
) -> tuple[str | None, bool]:
    """Return (dismiss_reason, wait_for_receipt) for a pending coordinator receipt."""
    if st.get("status") != "active":
        return f"task_{st.get('status')}", False
    intent_id = intent.get("id")
    if intent_id and intent_id != req_id:
        return "superseded_request", False
    receipt_missing = (
        saved.get("id") != req_id
        or receipt.get("request_id") != req_id
        or receipt.get("outcome") in (None, "paused")
    )
    if receipt_missing:
        if not intent_id or intent.get("phase") == "done":
            return "missing_receipt", False
        return None, True
    if receipt.get("stage") and receipt["stage"] != st.get("stage"):
        return "stage_advanced", False
    rev = receipt.get("history_revision")
    if type(rev) is int:
        history = st.get("history") or []
        if rev < 0 or rev > len(history) or any(
            not (isinstance(ev, dict) and _is_note_update(ev)) for ev in history[rev:]
        ):
            return "task_advanced", False
    return None, False


_COORDINATOR_LOG_STATE: dict[tuple[int, str], tuple[str, str]] = {}


def _log_coordinator_delivery(
    task_ref: TaskRef,
    req_id: str,
    session: Any,
    outcome: str,
    detail: dict[str, Any] | None = None,
) -> None:
    key = (task_ref.pk, req_id)
    raw_addr = session.get("address") if isinstance(session, dict) else ""
    addr = re.sub(r"[\r\n\s]+", "", str(raw_addr or "")) or "-"
    payload = detail if isinstance(detail, dict) else {}
    sig = redact_inbox_secret(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    if outcome in ("busy", "failed"):
        state = (outcome, sig)
        if _COORDINATOR_LOG_STATE.get(key) == state:
            return
        _COORDINATOR_LOG_STATE[key] = state
        print(
            f"{utc_now()} coordinator {outcome} task={task_ref.full_id} req={req_id[:8]} address={addr} detail={sig}",
            file=sys.stderr,
            flush=True,
        )
        return
    if _COORDINATOR_LOG_STATE.pop(key, None) is not None:
        suffix = f" detail={sig}" if payload else ""
        print(
            f"{utc_now()} coordinator {outcome} task={task_ref.full_id} req={req_id[:8]} address={addr}{suffix}",
            file=sys.stderr,
            flush=True,
        )


def _deliver_notices(task_ref: TaskRef, *, status: str | None = None) -> None:
    st: dict[str, Any] | None = None

    def _ensure_state() -> dict[str, Any]:
        nonlocal st
        if st is None:
            st = load_state(task_ref)
        return st

    intent = _read(_intent_path(task_ref))
    intent_id = intent.get("id")
    if (status is None or status == "active") and intent.get("phase") not in ("queued", "running"):
        raw_runtime = read_run_status_record(task_ref)
        if raw_runtime.get("outcome") in ("failed", "waiting_human"):
            cur_st = _ensure_state()
            if cur_st.get("status") == "active":
                runtime = read_run_status(task_ref, state=cur_st)
                rt_req = runtime.get("request_id")
                if runtime and not (rt_req and intent_id and intent_id != rt_req):
                    if runtime.get("outcome") == "failed":
                        queue_run_notice(
                            task_ref,
                            "blocked",
                            runtime["error"],
                            runtime["next_action"],
                            request_id=rt_req,
                            state=cur_st,
                            history_revision=runtime.get("history_revision"),
                        )
                    elif runtime.get("outcome") == "waiting_human":
                        recover_waiting_notice(task_ref, runtime, state=cur_st)
    directory = notifications_dir(task_ref)
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        notice = _read(path)
        if not notice or notice.get("delivered"):
            if notice and "coordinator" in notice:
                req_id = str(notice.get("request_id") or path.stem)
                dismissed = notice.get("dismissed")
                closed_outcome = f"dismissed:{dismissed}" if dismissed else "delivered"
                _log_coordinator_delivery(task_ref, req_id, notice.get("coordinator"), closed_outcome)
            continue
        if status is not None and status != "active":
            closed_reason = f"task_{status}"
            update_notification_if_pending(
                task_ref, path, lambda cur, r=closed_reason: {**cur, "delivered": True, "dismissed": r},
            )
            if "coordinator" in notice:
                req_id = str(notice.get("request_id") or path.stem)
                _log_coordinator_delivery(task_ref, req_id, notice.get("coordinator"), f"dismissed:{closed_reason}")
            continue
        cur_st = _ensure_state()
        if "coordinator" in notice:
            req_id = str(notice.get("request_id") or path.stem)
            saved = _read(_result_path(task_ref, req_id))
            receipt = saved.get("response") if isinstance(saved.get("response"), dict) else {}
            reason, wait_for_receipt = _coordinator_supersede_reason(cur_st, intent, req_id, saved, receipt)
            if reason is not None:
                update_notification_if_pending(
                    task_ref, path, lambda cur, r=reason: {**cur, "delivered": True, "dismissed": r},
                )
                _log_coordinator_delivery(task_ref, req_id, notice.get("coordinator"), f"dismissed:{reason}")
                continue
            if wait_for_receipt or notice.get("next_at", 0) > time.time():
                continue
            st = load_state(task_ref)
            intent = _read(_intent_path(task_ref))
            reason, wait_for_receipt = _coordinator_supersede_reason(st, intent, req_id, saved, receipt)
            if reason is not None:
                update_notification_if_pending(
                    task_ref, path, lambda cur, r=reason: {**cur, "delivered": True, "dismissed": r},
                )
                _log_coordinator_delivery(task_ref, req_id, notice.get("coordinator"), f"dismissed:{reason}")
                continue
            if wait_for_receipt:
                continue
            diag: dict[str, Any] = {}
            outcome = deliver_coordinator_receipt(notice["coordinator"], receipt, task_ref=task_ref, detail=diag)
            _log_coordinator_delivery(task_ref, req_id, notice.get("coordinator"), outcome, diag)
            if outcome == "delivered":
                update_notification_if_pending(
                    task_ref, path, lambda cur: {**cur, "delivered": True, "tries": cur.get("tries", 0) + 1},
                )
            elif outcome == "gone":
                update_notification_if_pending(
                    task_ref, path, lambda cur: {**cur, "delivered": True, "dismissed": "coordinator_gone"},
                )
            elif outcome == "busy":
                if notice.get("next_at", 0):
                    update_notification_if_pending(
                        task_ref, path, lambda cur: {**cur, "next_at": 0} if cur.get("next_at", 0) else None,
                    )
            else:
                def _apply_coord_fail(cur: dict[str, Any]) -> dict[str, Any]:
                    tries = cur.get("tries", 0) + 1
                    return {
                        **cur,
                        "delivered": False,
                        "tries": tries,
                        "next_at": time.time() + min(300, 2 ** min(tries, 9)),
                    }
                update_notification_if_pending(task_ref, path, _apply_coord_fail)
        else:
            if is_notice_stale(task_ref, cur_st, notice, intent=intent):
                stale_reason = f"task_{cur_st['status']}" if cur_st.get("status") != "active" else "stale"
                update_notification_if_pending(
                    task_ref, path, lambda cur, r=stale_reason: {**cur, "delivered": True, "dismissed": r},
                )
                continue
            if notice.get("next_at", 0) > time.time():
                continue
            st = load_state(task_ref)
            intent = _read(_intent_path(task_ref))
            if is_notice_stale(task_ref, st, notice, intent=intent):
                stale_reason = f"task_{st['status']}" if st.get("status") != "active" else "stale"
                update_notification_if_pending(
                    task_ref, path, lambda cur, r=stale_reason: {**cur, "delivered": True, "dismissed": r},
                )
                continue
            delivered = notify_herdr(notice["title"], notice["body"], sound="request")
            def _apply_op(cur: dict[str, Any], ok: bool = delivered) -> dict[str, Any]:
                tries = cur.get("tries", 0) + 1
                return {
                    **cur,
                    "delivered": ok,
                    "tries": tries,
                    "next_at": time.time() + min(300, 2 ** min(tries, 9)),
                }
            update_notification_if_pending(task_ref, path, _apply_op)


def _cleanup_pass(
    cleaned: set[int],
    cursor: list[int],
    *,
    settled_closed: set[int] | None = None,
) -> None:
    from runweld.engine.final_report import live_report_driver_pid
    from runweld.engine.task_terminal import close_task_terminal, has_task_terminal_state
    from runweld.engine.worker import cleanup_applied_worker, expire_abandoned_worker_requests

    ticket_pks = _reconcile_slots()
    raw_candidates = db.list_cleanup_attempt_candidates(exclude_ids=cleaned)
    candidate_pks = {task_pk for _attempt_id, task_pk in raw_candidates}
    pending_report_pks = {int(meta["task_pk"]) for meta in db.list_pending_final_reports()}
    tasks = db.list_task_refs()
    refs_by_pk = {tref.pk: (tref, status) for tref, status in tasks}

    if settled_closed is not None:
        settled_closed.intersection_update(refs_by_pk)
        for pk in list(settled_closed):
            if (
                refs_by_pk[pk][1] == "active"
                or pk in ticket_pks
                or pk in candidate_pks
                or pk in pending_report_pks
            ):
                settled_closed.discard(pk)

    attempts_by_pk: dict[int, list[dict[str, Any]]] = {}
    for tref, status in tasks:
        closed = status in ("merged", "completed", "cancelled")
        if closed and settled_closed is not None and tref.pk in settled_closed:
            continue
        attempts = db.list_attempts(tref.pk)
        attempts_by_pk[tref.pk] = attempts
        expire_abandoned_worker_requests(tref, attempts)

    candidates = [
        (attempt_id, refs_by_pk[task_pk][0])
        for attempt_id, task_pk in raw_candidates
        if task_pk in refs_by_pk
    ]
    if candidates:
        # Cap each sweep so new attempt IDs cannot delay a retry.
        ceiling = cursor[1] if len(cursor) > 1 else 0
        remaining = [item for item in candidates if cursor[0] < item[0] <= ceiling]
        if not remaining:
            cursor[:] = [0, candidates[-1][0]]
            remaining = candidates
        for attempt_id, tref in remaining[:2]:
            cursor[0] = attempt_id
            try:
                if cleanup_applied_worker(tref, attempt_id):
                    cleaned.add(attempt_id)
            except (OSError, RunweldError, ValueError):
                continue

    remaining_candidate_pks = {
        task_pk for attempt_id, task_pk in raw_candidates if attempt_id not in cleaned
    }

    for tref, status in tasks:
        closed = status in ("merged", "completed", "cancelled")
        if closed and settled_closed is not None and tref.pk in settled_closed:
            continue
        live_sup = _live_supervisor(tref) is not None
        lease = db.get_task_lease(tref.pk)
        lease_alive = bool(lease and db.attempt_process_alive(lease))
        worktree_ok = True
        try:
            if closed or (not live_sup and not lease_alive):
                from runweld.workflow.workspace import cleanup_phase_worktrees_for_task

                cleanup_phase_worktrees_for_task(tref, {"status": status})
        except (OSError, RunweldError, ValueError):
            worktree_ok = False
        terminal_ok = True
        terminal_present = False
        live_report = False
        try:
            terminal_present = has_task_terminal_state(tref)
            if terminal_present:
                live_report = live_report_driver_pid(tref) is not None
                if not live_sup and not live_report:
                    intent = _read(_intent_path(tref))
                    intent_active = intent.get("phase") in ("queued", "running", "stopping")
                    if closed or (not intent_active and not lease_alive):
                        close_task_terminal(tref)
                        terminal_present = has_task_terminal_state(tref)
        except (OSError, RunweldError, ValueError):
            terminal_ok = False
        if (
            closed
            and settled_closed is not None
            and worktree_ok
            and terminal_ok
            and not terminal_present
            and not live_sup
            and not live_report
            and not lease_alive
            and tref.pk not in remaining_candidate_pks
            and tref.pk not in ticket_pks
            and tref.pk not in pending_report_pks
        ):
            attempts = attempts_by_pk.get(tref.pk) or []
            has_live_or_unapplied = any(
                a["status"] == "running" or (a["status"] == "done" and not a.get("applied_at"))
                for a in attempts
            )
            if not has_live_or_unapplied:
                settled_closed.add(tref.pk)


def _reconcile_slots() -> set[int]:
    from runweld.engine.worker import worker_slot_finished

    tickets = resource_slots.tickets()
    if not tickets:
        return set()
    ticket_pks = {int(ticket["task_pk"]) for ticket in tickets}
    by_pk = {task_ref.pk: (task_ref, status) for task_ref, status in db.list_task_refs(task_pks=ticket_pks)}
    attempts: dict[int, dict[int, dict[str, Any]]] = {}
    host_cache: dict[str | None, dict[str, Any]] = {}
    for ticket in tickets:
        task_pk = ticket["task_pk"]
        if task_pk not in by_pk:
            continue
        task_ref, status = by_pk[task_pk]
        owner_alive = db.pid_matches(ticket["owner_pid"], ticket["owner_start_token"])
        if ticket["attempt_id"] is None:
            request_id = ticket["request_id"]
            if request_id.startswith("report:"):
                meta = db.get_final_report_meta(task_pk) or {}
                authorized = status == "merged" and (
                    meta.get("status") in ("pending", "running") and request_id == f"report:{meta.get('generation_id')}"
                )
            elif request_id:
                intent = _read(_intent_path(task_ref))
                authorized = status == "active" and intent.get("phase") in ("queued", "running") and (
                    intent.get("id") == request_id and _owns_intent(task_ref, intent)
                )
                if authorized and not owner_alive:
                    runtime = read_run_status_record(task_ref)
                    authorized = runtime.get("request_id") != request_id or runtime.get("outcome") not in (
                        "failed", "waiting_human", "stopped",
                    )
            else:
                authorized = status == "active" and owner_alive
            if not authorized:
                resource_slots.withdraw(task_pk, ticket_id=ticket["id"], owner_pid=ticket["owner_pid"])
            continue
        if task_pk not in attempts:
            attempts[task_pk] = {a["id"]: a for a in db.list_attempts(task_pk)}
        attempt = attempts[task_pk].get(ticket["attempt_id"])
        if attempt is None:
            continue
        if ticket["kind"] == "checks":
            if _check_group_exited(attempt):
                if attempt["status"] == "running":
                    _retire_check_without_result(attempt)
                else:
                    resource_slots.release(attempt["id"])
        elif not ticket["launch_started"] and not owner_alive:
            if attempt["status"] in ("running", "stopped"):
                _settle_unlaunched_agent(attempt["id"])
            else:
                resource_slots.release(attempt["id"])
        elif worker_slot_finished(task_ref, attempt, host_cache):
            resource_slots.release(attempt["id"])
    return ticket_pks


def _notice_pass(*, settled_closed: set[int] | None = None) -> None:
    tasks = db.list_task_refs()
    refs_by_pk = {tref.pk: status for tref, status in tasks}
    for key in [k for k in _COORDINATOR_LOG_STATE if k[0] not in refs_by_pk]:
        _COORDINATOR_LOG_STATE.pop(key, None)
    if settled_closed is not None:
        settled_closed.intersection_update(refs_by_pk)
        for pk in list(settled_closed):
            if refs_by_pk[pk] == "active":
                settled_closed.discard(pk)
    for tref, status in tasks:
        if status != "active" and settled_closed is not None and tref.pk in settled_closed:
            continue
        try:
            _deliver_notices(tref, status=status)
        except (OSError, RunweldError, ValueError):
            continue
        if status != "active" and settled_closed is not None:
            settled_closed.add(tref.pk)


def _stop_pass(*, settled_closed: set[int] | None = None) -> None:
    tasks = db.list_task_refs()
    refs_by_pk = {tref.pk: status for tref, status in tasks}
    if settled_closed is not None:
        settled_closed.intersection_update(refs_by_pk)
        for pk in list(settled_closed):
            if refs_by_pk[pk] == "active":
                settled_closed.discard(pk)
    for tref, status in tasks:
        if status != "active" and settled_closed is not None and tref.pk in settled_closed:
            continue
        if _read(_intent_path(tref)).get("phase") != "stopping":
            if status != "active" and settled_closed is not None:
                settled_closed.add(tref.pk)
            continue
        try:
            with _control(tref, blocking=False):
                if _read(_intent_path(tref)).get("phase") == "stopping":
                    _stop_locked(tref)
        except (OSError, RunweldError, ValueError):
            continue
        if status != "active" and settled_closed is not None and _read(_intent_path(tref)).get("phase") != "stopping":
            settled_closed.add(tref.pk)


def _inbox_pass() -> None:
    from runweld.engine.inbox import flush_inbox_outbox, sync_host_factories

    try:
        sync_host_factories()
        flush_inbox_outbox(limit=20)
    except Exception:
        print(redact_inbox_secret(traceback.format_exc()), file=sys.stderr, flush=True)


def _launch_report_driver(
    task_ref: TaskRef,
    generation_id: str,
    *,
    runner_bins: dict[str, str],
    hc_bin: str | None,
    env: dict[str, str],
) -> subprocess.Popen[bytes]:
    run_env = {**env, "RUNWELD_STATE_DIR": str(state_dir()), "RUNWELD_REPORT_DRIVER": "1"}
    run_env.pop("RUNWELD_HERDR_TERMINAL", None)
    run_env.pop("RUNWELD_SUPERVISOR_REQUEST", None)
    if hc_bin:
        run_env["RUNWELD_HC_BIN"] = hc_bin
    log_path = task_ref.task_dir / "logs" / "final-report.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    parent, child = socket.socketpair()
    with parent, child, log_path.open("ab") as log:
        proc = subprocess.Popen(
            [*_PYTHON_ENTRY, "final-report", str(child.fileno())],
            cwd=state_dir(),
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            pass_fds=(child.fileno(),),
            start_new_session=True,
        )
        _send(
            parent,
            {
                "project": task_ref.project.key,
                "task_id": task_ref.task_id,
                "generation_id": generation_id,
                "runner_bins": runner_bins,
                "hc_bin": hc_bin,
            },
        )
    return proc


def _reconcile_final_reports(
    forwarded_reports: dict[tuple[int, str], dict[str, Any]],
    report_children: dict[int, subprocess.Popen[bytes]], hosts: _RecoveryHosts,
) -> bool:
    from runweld.engine.final_report import live_report_driver_pid

    pending = db.list_pending_final_reports()
    if not pending:
        forwarded_reports.clear()
        return False
    pending_pks = [int(meta["task_pk"]) for meta in pending if meta.get("generation_id")]
    if not pending_pks:
        forwarded_reports.clear()
        return False
    refs_by_pk = {tref.pk: (tref, status) for tref, status in db.list_task_refs(task_pks=pending_pks)}
    valid_keys: set[tuple[int, str]] = set()
    has_active_reports = False
    for meta in pending:
        task_pk = int(meta["task_pk"])
        gen_id = str(meta.get("generation_id") or "")
        if not gen_id:
            continue
        pair = refs_by_pk.get(task_pk)
        if pair is None:
            continue
        tref, status = pair
        if not tref.task_dir.is_dir() or status != "merged":
            continue
        has_active_reports = True
        if live_report_driver_pid(tref) is not None:
            forwarded_reports.pop((task_pk, gen_id), None)
            continue
        valid_keys.add((task_pk, gen_id))
        hint = forwarded_reports.get((task_pk, gen_id)) or {}
        saved_hints = _read(tref.task_dir / ".final-report-hints.json")
        runner_bins = hint.get("runner_bins") or saved_hints.get("runner_bins") or {}
        hc_bin = hint.get("hc_bin") or saved_hints.get("hc_bin") or os.environ.get("RUNWELD_HC_BIN")
        if not _recovery_host_ready(task_pk, f"report:{gen_id}", hc_bin, hosts):
            continue
        env = hint.get("env") or _runtime_env()
        try:
            with _dispatch_control(shared=True):
                if not _read(_daemon_record()).get("accepting", True):
                    return True
                child = _launch_report_driver(
                    tref,
                    gen_id,
                    runner_bins=runner_bins,
                    hc_bin=hc_bin,
                    env=env,
                )
                report_children[child.pid] = child
                forwarded_reports.pop((task_pk, gen_id), None)
                valid_keys.discard((task_pk, gen_id))
        except (OSError, RunweldError):
            traceback.print_exc()
    for key in [k for k in forwarded_reports if k not in valid_keys]:
        forwarded_reports.pop(key, None)
    return has_active_reports


def _serve_daemon() -> None:
    global _DAEMON_WAKE_CALLBACK
    root = state_dir()
    with (root / "run-daemon.lock").open("a") as lock, socket.socket(socket.AF_INET) as server:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        stopping = False
        wake_closed = False
        wake_lock = threading.Lock()
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)

        def _signal_wake() -> None:
            if wake_closed:
                return
            with suppress(OSError):
                os.write(wake_w, b"\x01")

        def _thread_wake() -> None:
            with wake_lock:
                if wake_closed:
                    return
                with suppress(OSError):
                    os.write(wake_w, b"\x01")

        def _drain_wake() -> None:
            while True:
                try:
                    chunk = os.read(wake_r, 4096)
                    if not chunk:
                        break
                except OSError:
                    break

        in_main_thread = threading.current_thread() is threading.main_thread()
        prev_sigterm = signal.getsignal(signal.SIGTERM) if in_main_thread else None
        prev_sigint = signal.getsignal(signal.SIGINT) if in_main_thread else None
        prev_sigchld = signal.getsignal(signal.SIGCHLD) if in_main_thread else None

        def stop(_signal: int, _frame: Any) -> None:
            nonlocal stopping
            stopping = True
            _signal_wake()

        def _on_sigchld(_signal: int, _frame: Any) -> None:
            _signal_wake()

        if in_main_thread:
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            signal.signal(signal.SIGCHLD, _on_sigchld)

        server.bind(("127.0.0.1", 0))
        server.listen(16)
        server.setblocking(False)
        token = secrets.token_hex(32)
        meta = _daemon_record()
        _save_daemon_binaries()
        _write(meta, {"pid": os.getpid(), "token": db.process_start_token(os.getpid()),
                      "port": server.getsockname()[1], "auth": token, "owner_comment": True})
        forwarded: dict[tuple[int, str], dict[str, str]] = {}
        forwarded_reports: dict[tuple[int, str], dict[str, Any]] = {}
        children: dict[int, subprocess.Popen[bytes]] = {}
        report_children: dict[int, subprocess.Popen[bytes]] = {}
        hosts = _RecoveryHosts(on_probe_done=_thread_wake)
        cleaned: set[int] = set()
        cursor = [0]
        active_intent_pks: set[int] = set()
        settled_intent_closed: set[int] = set()
        settled_notice_closed: set[int] = set()
        settled_cleanup_closed: set[int] = set()
        settled_stop_closed: set[int] = set()
        notices = cleanup = stops = None
        inbox_flush: threading.Thread | None = None
        inbox_wake_requested = False
        _INBOX_WAKE_EVENT.clear()
        _DAEMON_WAKE_CALLBACK = _thread_wake
        next_maintenance = time.monotonic() + _DAEMON_ACTIVE_POLL_SECONDS
        active_work = False
        selector = selectors.DefaultSelector()
        selector.register(server, selectors.EVENT_READ, data="server")
        selector.register(wake_r, selectors.EVENT_READ, data="wake")
        try:
            while not stopping and meta.is_file():
                now = time.monotonic()
                wait_seconds = max(0.0, next_maintenance - now)
                if active_work:
                    wait_seconds = min(wait_seconds, _DAEMON_ACTIVE_POLL_SECONDS)
                try:
                    events = selector.select(timeout=wait_seconds)
                except InterruptedError:
                    events = []
                if stopping:
                    break
                for key, _mask in events:
                    if key.data == "wake":
                        _drain_wake()
                    elif key.data == "server":
                        while not stopping:
                            try:
                                client, _addr = server.accept()
                            except BlockingIOError:
                                break
                            except OSError:
                                break
                            with client:
                                client.settimeout(2)
                                try:
                                    message = _receive(client)
                                    if not stopping and secrets.compare_digest(message.get("token", ""), token):
                                        if "inbox_wake" in message:
                                            inbox_wake_requested = True
                                            _send(client, {"ok": True})
                                        elif "final_report" in message:
                                            req_fr = message["final_report"]
                                            tref = resolve_task_ref(project_slug=req_fr["project"], task_id=req_fr["task_id"])
                                            hc_cand = req_fr.get("hc_bin")
                                            if _is_executable_path(hc_cand) and hc_cand != os.environ.get("RUNWELD_HC_BIN"):
                                                os.environ["RUNWELD_HC_BIN"] = hc_cand
                                                _save_daemon_binaries()
                                            gen_id = str(req_fr.get("generation_id") or "")
                                            if not gen_id:
                                                cur_meta = db.get_final_report_meta(tref.pk)
                                                gen_id = str((cur_meta or {}).get("generation_id") or "")
                                            rbins = req_fr.get("runner_bins") if isinstance(req_fr.get("runner_bins"), dict) else {}
                                            if gen_id:
                                                forwarded_reports[(tref.pk, gen_id)] = {
                                                    "env": req_fr.get("env") if isinstance(req_fr.get("env"), dict) else _runtime_env(),
                                                    "runner_bins": rbins,
                                                    "hc_bin": hc_cand if _is_executable_path(hc_cand) else None,
                                                }
                                                with suppress(OSError):
                                                    _write(
                                                        tref.task_dir / ".final-report-hints.json",
                                                        {
                                                            "runner_bins": rbins,
                                                            "hc_bin": hc_cand if _is_executable_path(hc_cand) else None,
                                                        },
                                                    )
                                            _send(client, {"ok": True})
                                        else:
                                            request = message["request"]
                                            tref = resolve_task_ref(project_slug=request["project"], task_id=request["task_id"])
                                            try:
                                                ack = _submit(tref, request, forwarded)
                                            except RunweldError as exc:
                                                ack = {**_base_result(tref, detach=False), "ok": False,
                                                       "outcome": "failed", "error": exc.message}
                                            _send(client, ack)
                                except (OSError, ValueError, KeyError, TypeError, RecursionError, RunweldError):
                                    pass
                if stopping:
                    break
                children = {pid: child for pid, child in children.items() if child.poll() is None}
                report_children = {pid: child for pid, child in report_children.items() if child.poll() is None}
                maintain = time.monotonic() >= next_maintenance
                if maintain:
                    next_maintenance = time.monotonic() + _DAEMON_IDLE_SWEEP_SECONDS
                    if notices is None or not notices.is_alive():
                        notices = threading.Thread(
                            target=_notice_pass,
                            kwargs={"settled_closed": settled_notice_closed},
                            daemon=True,
                        )
                        notices.start()
                    if cleanup is None or not cleanup.is_alive():
                        cleanup = threading.Thread(
                            target=_cleanup_pass,
                            args=(cleaned, cursor),
                            kwargs={"settled_closed": settled_cleanup_closed},
                            daemon=True,
                        )
                        cleanup.start()
                    if stops is None or not stops.is_alive():
                        stops = threading.Thread(
                            target=_stop_pass,
                            kwargs={"settled_closed": settled_stop_closed},
                            daemon=True,
                        )
                        stops.start()
                    inbox_wake_requested = True
                if _INBOX_WAKE_EVENT.is_set():
                    _INBOX_WAKE_EVENT.clear()
                    inbox_wake_requested = True
                if inbox_wake_requested and (inbox_flush is None or not inbox_flush.is_alive()):
                    inbox_wake_requested = False
                    inbox_flush = threading.Thread(target=_inbox_pass, daemon=True)
                    inbox_flush.start()
                if maintain:
                    all_refs = db.list_task_refs()
                    all_pks = {tref.pk for tref, _status in all_refs}
                    settled_intent_closed.intersection_update(all_pks)
                    active_refs: list[tuple[TaskRef, str]] = []
                    unsettled_closed_refs: list[tuple[TaskRef, str]] = []
                    for tref, status in all_refs:
                        if status == "active":
                            settled_intent_closed.discard(tref.pk)
                            active_refs.append((tref, status))
                        elif tref.pk not in settled_intent_closed:
                            unsettled_closed_refs.append((tref, status))
                else:
                    active_refs = db.list_task_refs(statuses=("active",))
                    unsettled_closed_refs = []
                active_pks = {tref.pk for tref, _status in active_refs}
                unsettled_closed_pks = {tref.pk for tref, _status in unsettled_closed_refs}
                extra_pks = ({pk for pk, _req_id in forwarded} | active_intent_pks) - active_pks - unsettled_closed_pks
                extra_refs = db.list_task_refs(task_pks=extra_pks) if extra_pks else []
                found_pks = active_pks | unsettled_closed_pks | {tref.pk for tref, _status in extra_refs}
                for pk in extra_pks - found_pks:
                    _drop_forwarded(forwarded, pk)
                    active_intent_pks.discard(pk)
                has_active_intent = False
                for tref, status in (*active_refs, *extra_refs, *unsettled_closed_refs):
                    if not tref.task_dir.is_dir():
                        _drop_forwarded(forwarded, tref.pk)
                        active_intent_pks.discard(tref.pk)
                        if status != "active":
                            settled_intent_closed.add(tref.pk)
                        continue
                    if stopping or not _read(meta).get("accepting", True):
                        break
                    try:
                        if _reconcile(tref, forwarded, children, hosts):
                            has_active_intent = True
                            active_intent_pks.add(tref.pk)
                            settled_intent_closed.discard(tref.pk)
                        else:
                            active_intent_pks.discard(tref.pk)
                            if status != "active":
                                settled_intent_closed.add(tref.pk)
                    except BlockingIOError:
                        has_active_intent = True
                        active_intent_pks.add(tref.pk)
                        settled_intent_closed.discard(tref.pk)
                        continue
                    except Exception:
                        traceback.print_exc()
                has_pending_reports = False
                if not stopping and _read(meta).get("accepting", True):
                    try:
                        has_pending_reports = _reconcile_final_reports(forwarded_reports, report_children, hosts)
                    except Exception:
                        traceback.print_exc()
                    hosts.refresh()
                active_work = bool(
                    children
                    or report_children
                    or has_active_intent
                    or has_pending_reports
                    or hosts.active()
                    or forwarded
                    or forwarded_reports
                    or inbox_wake_requested
                    or _INBOX_WAKE_EVENT.is_set()
                )
        finally:
            if in_main_thread:
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigchld is not None:
                    signal.signal(signal.SIGCHLD, prev_sigchld)
            with wake_lock:
                wake_closed = True
                _DAEMON_WAKE_CALLBACK = None
                with suppress(OSError):
                    selector.close()
                with suppress(OSError):
                    os.close(wake_r)
                with suppress(OSError):
                    os.close(wake_w)
            meta.unlink(missing_ok=True)


def shell_check_result(attempt: dict[str, Any], *, cmd: str, head: str) -> dict[str, Any]:
    try:
        result = json.loads(attempt["result_json"] or "{}")
    except ValueError:
        return {}
    return result if isinstance(result, dict) and result.get("head") == head and result.get("cmd") == cmd else {}


LOST_CHECK = "Check process exited without a result"


def _retire_check_without_result(
    attempt: dict[str, Any], *, child_exited: bool = False, reason: str = LOST_CHECK,
) -> bool:
    with db.transaction() as conn:
        current = conn.execute("SELECT * FROM task_attempts WHERE id = ?", (attempt["id"],)).fetchone()
        if current is None or current["provider"] != "shell" or current["status"] != "running":
            return False
        if current["worker_pid"] is None and not child_exited:
            if db.pid_matches(current["owner_pid"], current["owner_start_token"]):
                return False
        # Recording terminal state also fences any helper that hasn't claimed the attempt.
        if not _check_group_exited(current):
            return False
        conn.execute(
            "UPDATE task_attempts SET status = 'stopped', ended_at = ?, error = ? WHERE id = ?",
            (utc_now(), reason, attempt["id"]),
        )
        resource_slots.release_in_tx(conn, attempt["id"])
        return True


def require_shell_check_head(cwd: Path, head: str, *, required: bool) -> None:
    if head_sha(cwd) != head:
        raise RunweldError("check-head-changed", f"Worktree HEAD no longer matches check revision {head[:12]}")
    if required:
        require_clean_tree(cwd)


class _CheckInputStamp(NamedTuple):
    files: dict[Path, tuple[int, int, int, int]]
    dirs: dict[Path, tuple[int, int, int, int]]
    ignored_children: dict[Path, dict[str, tuple[int, int, int | float | None, int | None]]]


def _check_input_stamp(cwd: Path) -> _CheckInputStamp:
    def index_paths(*flags: str) -> list[str]:
        env = None
        if any(k in os.environ for k in GIT_REPO_ENV_VARS):
            env = {k: v for k, v in os.environ.items() if k not in GIT_REPO_ENV_VARS}
        result = subprocess.run(["git", "ls-files", "-z", *flags], cwd=cwd, env=env, capture_output=True)
        if result.returncode:
            raise RunweldError("git-error", os.fsdecode(result.stderr).strip())
        return os.fsdecode(result.stdout).split("\0")

    tracked = [p for p in index_paths("--cached") if p]
    tracked_dirs: set[Path] = {cwd}
    files: dict[Path, tuple[int, int, int, int]] = {}
    for rel in tracked:
        path = cwd / rel
        parent = path.parent
        while parent != cwd and parent != parent.parent and parent not in tracked_dirs:
            tracked_dirs.add(parent)
            parent = parent.parent
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        files[path] = (st.st_ino, st.st_mode, st.st_mtime_ns, st.st_ctime_ns)

    ignored_raw = [p for p in index_paths("--others", "--ignored", "--exclude-standard", "--directory") if p]
    ignored_dirs: set[Path] = set()
    ignored_children: dict[Path, dict[str, tuple[int, int, int | float | None, int | None]]] = {}
    for rel in ignored_raw:
        path = cwd / rel.rstrip("/")
        if rel.endswith("/") and path not in tracked_dirs:
            ignored_dirs.add(path)
        cur = path
        while cur != cwd and cur.parent != cur and cur.parent not in tracked_dirs:
            ignored_dirs.add(cur.parent)
            cur = cur.parent
        if cur != cwd and cur.parent in tracked_dirs:
            if cur.name in ignored_children.get(cur.parent, ()):
                continue
            try:
                st = cur.lstat()
            except FileNotFoundError:
                continue
            mode_kind = stat.S_IFMT(st.st_mode)
            if stat.S_ISDIR(st.st_mode):
                child_sig: tuple[int, int, int | float | None, int | None] = (
                    st.st_ino,
                    mode_kind,
                    getattr(st, "st_birthtime", None),
                    None,
                )
            else:
                child_sig = (st.st_ino, mode_kind, st.st_ctime_ns, st.st_mtime_ns)
            ignored_children.setdefault(cur.parent, {})[cur.name] = child_sig

    # Directory timestamps also catch transient untracked inputs removed before the end.
    dirs: dict[Path, tuple[int, int, int, int]] = {}
    for root, subdirs, _ in os.walk(cwd):
        directory = Path(root)
        subdirs[:] = [
            name for name in subdirs
            if name != ".git" and (directory / name) not in ignored_dirs
        ]
        try:
            st = directory.lstat()
        except FileNotFoundError:
            continue
        dirs[directory] = (st.st_ino, st.st_mode, st.st_mtime_ns, st.st_ctime_ns)
    return _CheckInputStamp(files=files, dirs=dirs, ignored_children=ignored_children)


def _check_inputs_unchanged(before: _CheckInputStamp, after: _CheckInputStamp) -> bool:
    if before.files != after.files:
        return False
    if before.dirs.keys() != after.dirs.keys():
        return False
    for directory, b_stat in before.dirs.items():
        a_stat = after.dirs[directory]
        if b_stat == a_stat:
            continue
        if b_stat[:2] != a_stat[:2]:
            return False
        if before.ignored_children.get(directory, {}) == after.ignored_children.get(directory, {}):
            return False
    return True


def apply_shell_check(
    task_ref: TaskRef, attempt: dict[str, Any], *, cwd: Path, cycle_id: int,
    cmd: str, head: str, log_path: Path, retry_count: int = 0,
    equivalence_key: str | None = None, env_digest: str | None = None,
    role: str | None = None, params: Any = None, fixture: str | None = None,
    rerun_reason: str | None = None, force: bool = False,
) -> None:
    from runweld.engine.results import recovery_error, run_commands

    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM task_attempts WHERE task_pk = ? AND id = ? AND provider = 'shell'",
            (task_ref.pk, attempt["id"]),
        ).fetchone()
        if row is None:
            raise recovery_error(attempt, "the saved check no longer exists")
        saved = dict(row)
        state = load_state(task_ref)
        cycles = state["review"]["cycles"]
        if state["stage"] not in ("review", "judge") or not cycles or cycles[-1]["id"] != cycle_id:
            raise recovery_error(saved, "the review cycle changed")
        if task_worktree_path(task_ref, state).resolve() != cwd.resolve():
            raise recovery_error(saved, "the check worktree changed")
        require_on_branch(cwd, state["branch"])
        required = cmd in (state["run"]["checks"].get("required") or [])
        result = shell_check_result(saved, cmd=cmd, head=head)
        if saved["status"] not in ("done", "failed") or type(result.get("exit_code")) is not int:
            raise recovery_error(saved, "the check has no confirmed exit result")
        if required and result.get("clean") is not True:
            raise recovery_error(saved, "the check has no evidence it ran on clean inputs")
        require_shell_check_head(cwd, head, required=required)
        if saved["applied_at"]:
            return
        record_cmd = [
            "review", "checks", "record", task_ref.task_id, "--cmd", cmd,
            "--exit", str(result["exit_code"]), "--head", head, "--log", str(log_path),
            "--attempt-id", str(saved["id"]),
            "--clean" if result.get("clean") is True else "--dirty",
        ]
        if retry_count > 0:
            record_cmd.extend(["--retry-count", str(retry_count)])
        if equivalence_key:
            record_cmd.extend(["--equivalence-key", equivalence_key])
        if env_digest:
            record_cmd.extend(["--env-digest", env_digest])
        if role:
            record_cmd.extend(["--role", role])
        if params is not None:
            params_arg = json.dumps(params, sort_keys=True, ensure_ascii=False) if isinstance(params, dict) else str(params)
            record_cmd.extend(["--params", params_arg])
        if fixture:
            record_cmd.extend(["--fixture", fixture])
        if force:
            record_cmd.append("--force")
        if rerun_reason:
            record_cmd.extend(["--rerun-reason", rerun_reason])
        run_commands(task_ref, [record_cmd])
        require_shell_check_head(cwd, head, required=required)
        conn.execute("UPDATE task_attempts SET applied_at = ? WHERE id = ?", (utc_now(), saved["id"]))


async def run_shell_check(
    task_ref: TaskRef, attempt: dict[str, Any], *, cwd: Path, env: dict[str, str], log_path: Path,
    cmd: str, head: str, launch: bool, cancel: asyncio.Event, supervised: bool,
) -> dict[str, Any]:
    from runweld.engine.task_terminal import append_task_timeline

    attempt_id = attempt["id"]
    process = None
    deadline = time.monotonic() + 5
    watched_running = launch
    if launch and not cancel.is_set():
        try:
            with dispatch_permit(task_ref) if supervised else nullcontext(), log_path.open("ab") as log:
                target = []
                if supervised:
                    target = [task_ref.project.key, task_ref.task_id]
                    env = {**env, "RUNWELD_SUPERVISOR_REQUEST": os.environ["RUNWELD_SUPERVISOR_REQUEST"]}
                process = await asyncio.create_subprocess_exec(
                    *_PYTHON_ENTRY, "check", str(attempt_id), cmd, head, *target,
                    cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                )
        except DaemonPaused:
            defer_unstarted_dispatch(attempt_id)
            raise
        except OSError as exc:
            if _retire_check_without_result(attempt, child_exited=True):
                raise RunweldError("check-lost", LOST_CHECK) from exc
            raise
        append_task_timeline(
            task_ref,
            {
                "kind": "check.started",
                "attempt_id": attempt_id,
                "cmd": cmd,
                "head": head[:12],
                "msg": f"Check: {cmd}",
            },
        )
    while not cancel.is_set():
        current = next((a for a in db.list_attempts(task_ref.pk) if a["id"] == attempt_id), None)
        if current is None:
            break
        attempt = current
        if is_unstarted_dispatch(current):
            raise DaemonPaused
        if current["status"] != "running":
            if not _check_group_exited(current):
                await asyncio.sleep(0.1)
                continue
            resource_slots.release(attempt_id)
            if current["error"] == LOST_CHECK:
                raise RunweldError("check-lost", LOST_CHECK)
            result = shell_check_result(current, cmd=cmd, head=head)
            if current["status"] in ("done", "failed") and type(result.get("exit_code")) is int:
                if watched_running:
                    code = int(result["exit_code"])
                    append_task_timeline(
                        task_ref,
                        {
                            "kind": "check.finished",
                            "attempt_id": attempt_id,
                            "cmd": cmd,
                            "head": head[:12],
                            "exit_code": code,
                            "ok": code == 0,
                            "msg": f"Check {'passed' if code == 0 else f'failed (exit {code})'}: {cmd}",
                        },
                    )
                return current
            break
        watched_running = True
        if not current["worker_start_token"] or not db.pgid_matches(
            current["worker_pgid"], current["worker_pid"], current["worker_start_token"],
        ):
            if _retire_check_without_result(current, child_exited=process is not None and process.returncode is not None):
                raise RunweldError("check-lost", LOST_CHECK)
            if time.monotonic() >= deadline or (process is not None and process.returncode is not None):
                break
        await asyncio.sleep(0.1)
    if cancel.is_set():
        current = next((a for a in db.list_attempts(task_ref.pk) if a["id"] == attempt_id), None) or attempt
        pgid, pid, token = current["worker_pgid"], current["worker_pid"], current["worker_start_token"]
        if token and pgid == pid:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if _check_group_exited(current) or not db.pgid_matches(pgid, pid, token):
                    break
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, sig)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not _check_group_exited(current):
                    await asyncio.sleep(0.05)
        elif process is not None and process.returncode is None:
            await terminate_process_group(process)
        if current["status"] == "running":
            _retire_check_without_result(
                current, child_exited=launch and (process is None or process.returncode is not None),
                reason="stopped by user",
            )
        elif _check_group_exited(current):
            resource_slots.release(attempt_id)
        raise asyncio.CancelledError
    detail = attempt.get("error") or "no confirmed exit result"
    raise RunweldError("check-outcome-unknown", f"Check #{attempt_id} ({cmd} at {head[:12]}): {detail}", f"inspect {log_path}")


_SHELL_CHECK_TIMEOUT_SECONDS = 600.0
_SHELL_CHECK_KILL_GRACE_SECONDS = 2.0


class _CheckTerminated(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


def _positive_env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _terminate_process_group(process: subprocess.Popen[Any], *, grace: float = _SHELL_CHECK_KILL_GRACE_SECONDS) -> None:
    """Terminate a shell check subprocess and its full process tree (SIGTERM -> grace -> SIGKILL).

    Works whether `process` runs in its own session (`start_new_session=True`) or inside the
    check helper's dedicated session/process group (`worker_pgid`), and also tracks descendants
    that started their own sub-sessions before sending any signal.
    """
    my_pid = os.getpid()
    my_pgid = os.getpgrp()
    own_pgid = my_pgid if my_pgid == my_pid else None
    in_main_thread = threading.current_thread() is threading.main_thread()

    tracked_tokens: dict[int, str] = {}
    child_pgids: dict[int, tuple[int | None, str]] = {}

    def _record_pid(pid: int) -> None:
        if pid <= 1 or pid == my_pid or pid in tracked_tokens:
            return
        tracked_tokens[pid] = db.process_start_token(pid)

    def _record_child_pgid(pgid: int, member_pid: int | None = None, member_token: str = "") -> None:
        if pgid <= 1 or pgid == my_pgid:
            return
        existing = child_pgids.get(pgid)
        if existing is None or (member_pid == pgid and existing[0] != pgid):
            token = member_token or (db.process_start_token(pgid) if member_pid == pgid else "")
            leader_pid = member_pid if member_pid == pgid else (existing[0] if existing else None)
            child_pgids[pgid] = (leader_pid, token)

    def _discover_targets() -> list[dict[str, Any]]:
        root = my_pid if own_pgid is not None else process.pid
        descendants = db.list_descendant_processes(root, pgid=own_pgid)
        if process.poll() is None:
            _record_pid(process.pid)
            with suppress(ProcessLookupError, PermissionError, OSError):
                proc_pgid = os.getpgid(process.pid)
                if proc_pgid != my_pgid:
                    _record_child_pgid(proc_pgid, process.pid, tracked_tokens.get(process.pid, ""))
        for entry in descendants:
            epid = int(entry["pid"])
            epgid = int(entry["pgid"])
            _record_pid(epid)
            if epgid != my_pgid:
                _record_child_pgid(epgid, epid, tracked_tokens.get(epid, ""))
        return descendants

    def _signal_pid(pid: int, sig: int, *, allow_unverified: bool = False) -> None:
        token = tracked_tokens.get(pid, "")
        if token:
            if not db.pid_matches(pid, token):
                return
        elif not allow_unverified and (pid != process.pid or process.poll() is not None):
            return
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, sig)

    def _signal_child_pgid(pgid: int, sig: int) -> None:
        leader_pid, leader_token = child_pgids[pgid]
        if not db.pgid_matches(pgid, leader_pid, leader_token):
            return
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)

    def _signal_own_pgid_term() -> bool:
        if own_pgid is None or not in_main_thread:
            return False
        prev = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(own_pgid, signal.SIGTERM)
        finally:
            signal.signal(signal.SIGTERM, prev)
        return True

    def _any_tracked_alive() -> bool:
        if process.poll() is None:
            return True
        for pid, token in list(tracked_tokens.items()):
            if token and db.pid_matches(pid, token):
                return True
        for pgid, (leader_pid, leader_token) in list(child_pgids.items()):
            if db.pgid_matches(pgid, leader_pid, leader_token):
                return True
        return False

    initial = _discover_targets()
    fresh_pids = {int(entry["pid"]) for entry in initial}
    sent_own_group_term = _signal_own_pgid_term()
    for pgid in list(child_pgids):
        _signal_child_pgid(pgid, signal.SIGTERM)
    if not sent_own_group_term:
        for pid in list(tracked_tokens):
            _signal_pid(pid, signal.SIGTERM, allow_unverified=pid in fresh_pids)

    deadline = time.monotonic() + max(0.0, grace)
    while True:
        waited = False
        if process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                waited = True
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=min(0.05, remaining))
        if not _any_tracked_alive():
            late = _discover_targets()
            if not late and not _any_tracked_alive():
                return
            late_pids = {int(entry["pid"]) for entry in late}
            for entry in late:
                epgid = int(entry["pgid"])
                epid = int(entry["pid"])
                if epgid != my_pgid and epgid in child_pgids:
                    _signal_child_pgid(epgid, signal.SIGTERM)
                else:
                    _signal_pid(epid, signal.SIGTERM, allow_unverified=epid in late_pids)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not waited:
            time.sleep(min(0.05, remaining))

    kill_deadline = time.monotonic() + 2.0
    while True:
        late = _discover_targets()
        late_pids = {int(entry["pid"]) for entry in late}
        for pgid in list(child_pgids):
            _signal_child_pgid(pgid, signal.SIGKILL)
        for pid in list(tracked_tokens):
            _signal_pid(pid, signal.SIGKILL, allow_unverified=pid in late_pids)
        if process.poll() is None:
            with suppress(ProcessLookupError, OSError):
                process.kill()
            with suppress(subprocess.TimeoutExpired, OSError):
                process.wait(timeout=0.2)
        if not late and not _any_tracked_alive():
            break
        if time.monotonic() >= kill_deadline:
            break
        time.sleep(0.05)
    if process.poll() is None:
        with suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=1.0)


def _shell_check_main(
    attempt_id: int,
    cmd: str,
    head: str,
    task_ref: TaskRef | None,
    *,
    timeout: float | None = None,
    kill_grace: float | None = None,
) -> None:
    pid = os.getpid()
    token = db.process_start_token(pid)
    with db.transaction() as conn:
        reserved = conn.execute(
            """SELECT a.task_pk, a.stage FROM task_attempts a JOIN task_leases l ON l.task_pk = a.task_pk
               WHERE a.id = ? AND a.status = 'running' AND a.provider = 'shell'
               AND a.worker_pid IS NULL AND a.owner_pid = l.owner_pid AND a.owner_start_token = l.owner_start_token""",
            (attempt_id,),
        ).fetchone()
        if not token or reserved is None or (task_ref is not None and reserved["task_pk"] != task_ref.pk):
            return
        conn.execute(
            "UPDATE task_attempts SET worker_pid = ?, worker_pgid = ?, worker_start_token = ? WHERE id = ?",
            (pid, os.getpgrp(), token, attempt_id),
        )
    check_timeout = (
        _positive_env_float("RUNWELD_CHECK_TIMEOUT_SECONDS", _SHELL_CHECK_TIMEOUT_SECONDS)
        if timeout is None
        else timeout
    )
    check_kill_grace = (
        _positive_env_float("RUNWELD_CHECK_KILL_GRACE_SECONDS", _SHELL_CHECK_KILL_GRACE_SECONDS)
        if kill_grace is None
        else kill_grace
    )
    timed_out = False
    cleaning_up = False
    terminated_sig: int | None = None
    process: subprocess.Popen[bytes] | None = None
    is_baseline = reserved["stage"] == "plan"

    def _handle_terminate(signum: int, _frame: Any) -> None:
        nonlocal terminated_sig
        terminated_sig = signum
        if not cleaning_up:
            raise _CheckTerminated(signum)

    in_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.getsignal(signal.SIGTERM) if in_main_thread else None
    if in_main_thread:
        signal.signal(signal.SIGTERM, _handle_terminate)
    try:
        cwd = Path.cwd()
        state = db.load_task_state(reserved["task_pk"])
        require_on_branch(cwd, state["branch"])
        if is_baseline:
            if head_sha(cwd) != head:
                raise RunweldError("check-head-changed", f"Worktree HEAD no longer matches baseline base {head[:12]}")
            if tracked_dirty_paths(cwd):
                raise RunweldError("dirty-tree", "Tracked worktree files are dirty before baseline check")
            required = False
            before = None
        else:
            required = cmd in (state["run"]["checks"].get("required") or [])
            require_shell_check_head(cwd, head, required=required)
            was_clean = not dirty_paths(cwd)
            before = _check_input_stamp(cwd) if (required or was_clean) else None
        with dispatch_permit(task_ref) if task_ref is not None else nullcontext():
            process = subprocess.Popen(cmd, shell=True)
        with process:
            try:
                code = process.wait(timeout=check_timeout)
            except subprocess.TimeoutExpired:
                cleaning_up = True
                try:
                    _terminate_process_group(process, grace=check_kill_grace)
                finally:
                    cleaning_up = False
                if terminated_sig is not None:
                    raise _CheckTerminated(terminated_sig) from None
                code, timed_out = 124, True
                print("Check timed out", flush=True)
            except BaseException:
                cleaning_up = True
                try:
                    sig_grace = min(check_kill_grace, 1.0) if terminated_sig is not None else check_kill_grace
                    _terminate_process_group(process, grace=sig_grace)
                finally:
                    cleaning_up = False
                raise
        require_on_branch(cwd, state["branch"])
        if is_baseline:
            if head_sha(cwd) != head:
                raise RunweldError("check-head-changed", f"Worktree HEAD changed during baseline check (expected {head[:12]})")
            if tracked_dirty_paths(cwd):
                raise RunweldError("dirty-tree", "Tracked worktree files changed during baseline check")
            clean_flag = True
        else:
            require_shell_check_head(cwd, head, required=required)
            inputs_unchanged = before is None or _check_inputs_unchanged(before, _check_input_stamp(cwd))
            if required and before is not None and not inputs_unchanged:
                raise RunweldError("check-input-changed", "Worktree inputs changed while the required check was running")
            clean_flag = bool(was_clean and not dirty_paths(cwd) and inputs_unchanged)
        db.finish_attempt(
            attempt_id, status="done" if code == 0 else "failed", summary=f"exit {code}: {cmd}",
            result_json={"cmd": cmd, "head": head, "exit_code": code, "clean": clean_flag},
        )
    except DaemonPaused:
        defer_unstarted_dispatch(attempt_id)
    except (OSError, RunweldError) as exc:
        print(str(exc), flush=True)
        invalidated = isinstance(exc, RunweldError) and exc.code in {
            "dirty-tree", "wrong-branch", "check-input-changed", "check-head-changed",
        }
        db.finish_attempt(
            attempt_id, status="failed", error=str(exc),
            result_json={"cmd": cmd, "head": head, "invalidated": True} if invalidated else None,
        )
    except _CheckTerminated:
        if process is not None and process.poll() is None:
            cleaning_up = True
            try:
                _terminate_process_group(process, grace=min(check_kill_grace, 1.0))
            finally:
                cleaning_up = False
    finally:
        if in_main_thread and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if (timed_out or terminated_sig is not None) and os.getpgrp() == pid:
            for entry in db.list_descendant_processes(pid, pgid=pid):
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.kill(int(entry["pid"]), signal.SIGKILL)
    if terminated_sig is not None:
        with suppress(OSError):
            sys.stdout.flush()
            sys.stderr.flush()
        if in_main_thread and prev_sigterm in (signal.SIG_DFL, None):
            signal.signal(terminated_sig, signal.SIG_DFL)
            os.kill(pid, terminated_sig)
        else:
            sys.exit(128 + terminated_sig)


async def _drive(task_ref: TaskRef, request: dict[str, Any]) -> dict[str, Any]:
    from runweld.engine.runner import TaskOrchestrator

    orch = TaskOrchestrator(
        owner_kind="supervisor", binary_overrides=request["runner_bins"], max_parallel_phases=request["max_parallel"],
    )
    cancel = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, cancel.set)

    def log_event(event: dict[str, Any]) -> None:
        att = event.get("attempt")
        if att and event["type"] in ("attempt.started", "attempt.finished"):
            print(f"{event['at']} {event['type']} #{att['id']} {att['stage']}/{att['subkey']} "
                  f"[{att['status']}] {att.get('error') or att.get('summary') or ''}", flush=True)

    orch.subscribe(log_event)
    if request.get("baseline_only"):
        return await orch.drive_baseline(
            task_ref,
            cancel_event=cancel,
            request_id=request.get("id"),
        )
    return await orch.drive_task(
        task_ref,
        cancel_event=cancel,
        grant_round=bool(request.get("grant_round")),
        owner_comment=request.get("owner_comment"),
        round_decision=request.get("round_decision"),
        clear_blocker=bool(request.get("clear_blocker")),
        prep=bool(request.get("prep")),
        message=request.get("message"),
        request_id=request.get("id"),
    )


def _main() -> None:
    mode = sys.argv[1]
    if mode == "daemon":
        _serve_daemon()
        return
    if mode == "check":
        task_ref = resolve_task_ref(project_slug=sys.argv[5], task_id=sys.argv[6]) if len(sys.argv) > 5 else None
        _shell_check_main(int(sys.argv[2]), sys.argv[3], sys.argv[4], task_ref)
        return
    if mode == "final-report":
        with socket.socket(fileno=int(sys.argv[2])) as client:
            with client.makefile("rb") as handle:
                line = handle.readline()
            if not line:
                return
            req_fr = json.loads(line)
        tref = resolve_task_ref(project_slug=req_fr["project"], task_id=req_fr["task_id"])
        from runweld.engine.final_report import drive_final_report

        drive_final_report(
            tref,
            str(req_fr["generation_id"]),
            runner_bins=req_fr.get("runner_bins") or {},
            hc_bin=req_fr.get("hc_bin"),
        )
        return
    with socket.socket(fileno=int(sys.argv[2])) as client:
        with client.makefile("rb") as handle:
            line = handle.readline()
        if not line:
            return
        request = json.loads(line)

    task_ref = resolve_task_ref(project_slug=request["project"], task_id=request["task_id"])
    if not _owns_intent(task_ref, request) or request["id"] != os.environ.get("RUNWELD_SUPERVISOR_REQUEST"):
        return
    try:
        result = asyncio.run(_drive(task_ref, request))
        if result["outcome"] == "already_running":
            result.update(state="running", error="A live Engine or worker owns this task/worktree. Inspect it before starting another run.")
    except Exception as exc:
        traceback.print_exc()
        step = read_run_status(task_ref).get("step") or load_state(task_ref)["stage"]
        failure = record_run_failure(
            task_ref,
            step,
            str(exc),
            workers_started=sum(1 for a in db.list_attempts(task_ref.pk) if a["id"] > request.get("after_attempt", 0)),
        )
        result = {"ok": False, "outcome": "failed", "state": "blocked", **failure}
        from runweld.engine.task_terminal import append_task_timeline, close_task_terminal

        err_msg = str(failure.get("error") or exc)
        append_task_timeline(
            task_ref,
            {"kind": "run.finished", "outcome": "failed", "stage": step, "state": "error", "msg": err_msg},
        )
        with suppress(Exception):
            close_task_terminal(task_ref, hc_bin=request.get("hc_bin"), final_state="error", final_msg=err_msg)
    _save_result(task_ref, request, result, pid=os.getpid())
