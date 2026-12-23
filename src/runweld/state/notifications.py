"""Task notification directory locking, tombstone dismissal, and atomic pending updates."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import fcntl
import json
from pathlib import Path
from typing import Any

from runweld.core.io import atomic_write_text, read_direct_bytes
from runweld.core.models import TaskRef

NOTIFICATION_RESOLUTION_ACTIONS = frozenset(
    {
        "build.unblocked",
        "build.decision",
        "build.grant",
        "judge.answer",
        "clarify.save",
        "clarify.bug.save",
        "prototype.save",
        "plan.message",
        "plan.import",
        "plan.baseline.run",
        "plan.baseline.record",
        "plan.baseline.accept",
        "review.deviation.approve",
        "finish.link",
    }
)


def notifications_dir(task_ref: TaskRef) -> Path:
    return task_ref.task_dir / ".run-notifications"


@contextlib.contextmanager
def notification_lock(task_ref: TaskRef) -> Iterator[None]:
    directory = notifications_dir(task_ref)
    directory.mkdir(exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read_notice(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(read_direct_bytes(path))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def dismiss_task_notifications(
    task_ref: TaskRef,
    *,
    include_coordinator: bool = False,
    exclude_request_id: str | None = None,
    reason: str = "superseded",
) -> int:
    """Tombstone undelivered task notices while preserving dedupe files on disk."""
    directory = notifications_dir(task_ref)
    if not directory.is_dir():
        return 0
    dismissed = 0
    with notification_lock(task_ref):
        for path in sorted(directory.glob("*.json")):
            notice = _read_notice(path)
            if not notice or notice.get("delivered"):
                continue
            if "coordinator" in notice and not include_coordinator:
                continue
            if exclude_request_id and (
                notice.get("request_id") == exclude_request_id or path.stem == exclude_request_id
            ):
                continue
            updated = {**notice, "delivered": True, "dismissed": reason}
            atomic_write_text(path, json.dumps(updated) + "\n", mode=0o600)
            dismissed += 1
    return dismissed


def update_notification_if_pending(
    task_ref: TaskRef,
    path: Path,
    updater: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> bool:
    """Atomically update a notice under lock only if it is still present and undelivered."""
    directory = notifications_dir(task_ref)
    if not directory.is_dir():
        return False
    with notification_lock(task_ref):
        notice = _read_notice(path)
        if not notice or notice.get("delivered"):
            return False
        updated = updater(dict(notice))
        if updated is None:
            return False
        atomic_write_text(path, json.dumps(updated) + "\n", mode=0o600)
        return True
