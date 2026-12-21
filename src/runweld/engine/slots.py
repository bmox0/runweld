"""Wait outside launch permits and SQLite writes for a durable slot."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
import os
from typing import Any

from runweld.core.models import TaskRef
from runweld.errors import RunweldError
from runweld.state.process import process_start_token
from runweld.state.repos import resource_slots


async def reserve_slot(
    task_ref: TaskRef, *, kind: str, stage: str, role: str, subkey: str,
    permit: Callable[[], AbstractContextManager[None]], reserve: Callable[[], dict[str, Any]],
    cancel: asyncio.Event | None = None, report_generation: str = "",
) -> dict[str, Any]:
    from runweld.engine.supervisor import DaemonPaused

    request_id = f"report:{report_generation}" if report_generation else os.environ.get("RUNWELD_SUPERVISOR_REQUEST", "")
    owner_pid = os.getpid()
    owner_token = process_start_token(owner_pid)
    if not owner_token:
        raise RunweldError("slot-owner-unconfirmed", "The slot requester could not be identified")
    ticket_id = None
    try:
        while True:
            if cancel is not None and cancel.is_set():
                raise asyncio.CancelledError
            with permit():
                ready = True if ticket_id is None else resource_slots.eligible(ticket_id, kind)
                if ready is None:
                    raise asyncio.CancelledError
                if ready:
                    ticket_id, attempt = resource_slots.admit(
                        task_ref.pk, kind=kind, stage=stage, role=role, subkey=subkey, request_id=request_id,
                        owner_pid=owner_pid, owner_start_token=owner_token, reserve=reserve,
                    )
                    if attempt is not None:
                        return attempt
            await asyncio.sleep(0.25)
    except DaemonPaused:
        raise
    except BaseException:
        if ticket_id is not None:
            resource_slots.withdraw(task_ref.pk, ticket_id=ticket_id)
        raise
