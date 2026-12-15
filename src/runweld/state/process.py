"""OS-level process identity probing, PID/PGID liveness checks, and safe task process termination."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import signal
import sqlite3
import struct
import sys
import time
from typing import Any, Callable

from runweld.core.schema import utc_now
from runweld.state.connection import readonly, transaction

_DARWIN_LIBC: Any | None = None
_DARWIN_LIBC_LOADED = False
_PROC_PIDTBSDINFO = 3
_PROC_BSDINFO_SIZE = 136
_DARWIN_SZOMB = 5


def _get_darwin_libc() -> Any | None:
    global _DARWIN_LIBC, _DARWIN_LIBC_LOADED
    if not _DARWIN_LIBC_LOADED:
        _DARWIN_LIBC_LOADED = True
        if sys.platform == "darwin":
            try:
                _DARWIN_LIBC = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            except OSError:
                _DARWIN_LIBC = None
    return _DARWIN_LIBC


def _probe_process_info(pid: int | None) -> tuple[bool, str]:
    """Return `(alive_non_zombie, start_token)` without spawning any subprocess."""
    if pid is None or int(pid) <= 1:
        return False, ""
    ipid = int(pid)
    if sys.platform == "darwin":
        libc = _get_darwin_libc()
        if libc is not None:
            buf = ctypes.create_string_buffer(_PROC_BSDINFO_SIZE)
            try:
                n = libc.proc_pidinfo(ipid, _PROC_PIDTBSDINFO, 0, buf, _PROC_BSDINFO_SIZE)
            except Exception:
                n = -1
            if n >= _PROC_BSDINFO_SIZE:
                vals = struct.unpack("<12I16s32s5IiQQ", buf.raw)
                status = vals[1]
                if status == _DARWIN_SZOMB:
                    return False, ""
                return True, f"darwin:{vals[20]}.{vals[21]:06d}"
            # proc_pidinfo returns 0 when the PID does not exist (or cannot be inspected under EPERM)
            if not pid_alive(ipid):
                return False, ""
            return True, ""
    elif sys.platform.startswith("linux"):
        stat_path = Path(f"/proc/{ipid}/stat")
        try:
            raw = stat_path.read_text(encoding="ascii", errors="replace")
        except OSError:
            return pid_alive(ipid), ""
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2 :].split()
            if len(fields) > 19:
                state_ch = fields[0]
                if state_ch in ("Z", "X", "x"):
                    return False, ""
                return True, f"linux:{fields[19]}"
    return pid_alive(ipid), ""


def process_start_token(pid: int | None) -> str:
    """Return an OS-level process start identity token for `pid`, or `''` if dead/unavailable."""
    alive, token = _probe_process_info(pid)
    return token if alive else ""


def pid_alive(pid: int | None) -> bool:
    if pid is None or int(pid) <= 1:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pid_matches(pid: int | None, expected_token: str | None = None) -> bool:
    """Return True iff `pid` is live (non-zombie) and matches `expected_token` (guards against PID reuse)."""
    if not pid_alive(pid):
        return False
    alive, cur_token = _probe_process_info(pid)
    if not alive:
        return False
    exp = str(expected_token or "").strip()
    if exp:
        if not cur_token:
            return False
        return cur_token == exp
    return True


def pgid_alive(pgid: int | None) -> bool:
    if pgid is None or int(pgid) <= 1:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pgid_matches(
    pgid: int | None,
    worker_pid: int | None = None,
    worker_token: str | None = None,
) -> bool:
    """Return True iff `pgid` is live and has not been recycled by an unrelated process group."""
    if not pgid_alive(pgid):
        return False
    exp = str(worker_token or "").strip()
    if worker_pid is not None and exp:
        # If the leader PID is alive with a DIFFERENT start token, the old process group exited
        # and the OS recycled the PID/PGID for an unrelated process.
        if pid_alive(worker_pid) and not pid_matches(worker_pid, exp):
            return False
    return True


def _row_field(row: dict[str, Any] | sqlite3.Row, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return row[key] if key in row.keys() else default


def attempt_process_alive(attempt: dict[str, Any] | sqlite3.Row) -> bool:
    worker_pgid = _row_field(attempt, "worker_pgid")
    worker_pid = _row_field(attempt, "worker_pid")
    worker_token = _row_field(attempt, "worker_start_token", "")
    owner_pid = _row_field(attempt, "owner_pid")
    owner_token = _row_field(attempt, "owner_start_token", "")
    if pgid_matches(worker_pgid, worker_pid, worker_token):
        return True
    if pid_matches(worker_pid, worker_token):
        return True
    if pid_matches(owner_pid, owner_token):
        return True
    return False


def stop_task_processes(
    task_pk: int,
    *,
    grace_seconds: float = 3.0,
    kill_grace_seconds: float = 2.0,
    on_herdr_stop: Callable[[str], bool] | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Safely terminate verified live owner/worker processes for a single task (PID-reuse safe).

    Guarantees:
    - Strictly scoped to `task_pk` (never signals processes of sibling tasks).
    - Verifies OS start tokens (`pid_matches` / `pgid_matches`) before EVERY signal so a recycled
      PID can never kill an unrelated process.
    - Signals verified owner (`runweld run`) first so it can shut down its parallel workers
      cooperatively, preserving task state and releasing its lease cleanly.
    - Cleans up dead attempts/leases for `task_pk` only; never cancels the task.
    """
    self_pid = os.getpid()
    try:
        self_pgid = os.getpgid(self_pid)
    except OSError:
        self_pgid = self_pid

    owners: dict[int, str] = {}
    worker_pgids: dict[int, tuple[int | None, str]] = {}
    worker_pids: dict[int, str] = {}
    herdr_terminals: set[str] = set()

    with readonly(db_file) as conn:
        lease_rows = conn.execute(
            "SELECT owner_pid, owner_start_token, worker_pid, worker_pgid, worker_start_token, herdr_terminal "
            "FROM task_leases WHERE task_pk = ?",
            (task_pk,),
        ).fetchall()
        att_rows = conn.execute(
            "SELECT owner_pid, owner_start_token, worker_pid, worker_pgid, worker_start_token "
            "FROM task_attempts WHERE task_pk = ? AND status = 'running'",
            (task_pk,),
        ).fetchall()

    for row in (*lease_rows, *att_rows):
        ht = str(_row_field(row, "herdr_terminal", "") or "").strip()
        if ht:
            herdr_terminals.add(ht)
        opid = row["owner_pid"]
        otok = str(_row_field(row, "owner_start_token", "") or "")
        if opid is not None and int(opid) != self_pid and pid_matches(int(opid), otok):
            owners[int(opid)] = otok
        wpid = row["worker_pid"]
        wpgid = row["worker_pgid"]
        wtok = str(_row_field(row, "worker_start_token", "") or "")
        if wpgid is not None and int(wpgid) != self_pgid and pgid_matches(int(wpgid), wpid, wtok):
            worker_pgids[int(wpgid)] = (int(wpid) if wpid is not None else None, wtok)
        elif wpid is not None and int(wpid) != self_pid and pid_matches(int(wpid), wtok):
            worker_pids[int(wpid)] = wtok

    signaled_owners: list[int] = []
    signaled_workers: list[int] = []
    stopped_herdr: list[str] = []

    def _any_target_alive() -> bool:
        if any(pid_matches(p, tok) for p, tok in owners.items()):
            return True
        if any(pgid_matches(g, wp, tok) for g, (wp, tok) in worker_pgids.items()):
            return True
        if any(pid_matches(p, tok) for p, tok in worker_pids.items()):
            return True
        return False

    # Step 1: Cooperative SIGTERM to verified owner(s) first so `runweld run` cleans up gracefully
    for opid, otok in list(owners.items()):
        if pid_matches(opid, otok):
            try:
                os.kill(opid, signal.SIGTERM)
                signaled_owners.append(opid)
            except OSError:
                pass

    if signaled_owners:
        deadline = time.monotonic() + max(0.2, grace_seconds)
        while time.monotonic() < deadline and _any_target_alive():
            time.sleep(0.05)

    # Step 2: Re-check for any orphaned or still-alive verified workers (or freshly spawned ones)
    with readonly(db_file) as conn:
        for row in conn.execute(
            "SELECT worker_pid, worker_pgid, worker_start_token FROM task_attempts WHERE task_pk = ? AND status = 'running'",
            (task_pk,),
        ).fetchall():
            wpid = row["worker_pid"]
            wpgid = row["worker_pgid"]
            wtok = str(_row_field(row, "worker_start_token", "") or "")
            if wpgid is not None and int(wpgid) != self_pgid and pgid_matches(int(wpgid), wpid, wtok):
                worker_pgids[int(wpgid)] = (int(wpid) if wpid is not None else None, wtok)
            elif wpid is not None and int(wpid) != self_pid and pid_matches(int(wpid), wtok):
                worker_pids[int(wpid)] = wtok

    for wpgid, (wpid, wtok) in list(worker_pgids.items()):
        if pgid_matches(wpgid, wpid, wtok):
            try:
                os.killpg(wpgid, signal.SIGTERM)
                signaled_workers.append(wpgid)
            except OSError:
                pass
    for wpid, wtok in list(worker_pids.items()):
        if pid_matches(wpid, wtok):
            try:
                os.kill(wpid, signal.SIGTERM)
                signaled_workers.append(wpid)
            except OSError:
                pass

    if signaled_workers:
        deadline = time.monotonic() + max(0.2, kill_grace_seconds)
        while time.monotonic() < deadline and _any_target_alive():
            time.sleep(0.05)

    # Step 3: Force SIGKILL ONLY on verified targets that ignored SIGTERM
    for wpgid, (wpid, wtok) in list(worker_pgids.items()):
        if pgid_matches(wpgid, wpid, wtok):
            try:
                os.killpg(wpgid, signal.SIGKILL)
            except OSError:
                pass
    for wpid, wtok in list(worker_pids.items()):
        if pid_matches(wpid, wtok):
            try:
                os.kill(wpid, signal.SIGKILL)
            except OSError:
                pass
    for opid, otok in list(owners.items()):
        if pid_matches(opid, otok):
            try:
                os.kill(opid, signal.SIGKILL)
            except OSError:
                pass

    if _any_target_alive():
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _any_target_alive():
            time.sleep(0.05)

    # Step 4: Ask Herdr callback to stop/clean up any recorded herdr terminal if still active
    if on_herdr_stop is not None:
        for hterm in sorted(herdr_terminals):
            try:
                if on_herdr_stop(hterm):
                    stopped_herdr.append(hterm)
            except Exception:
                pass

    still_alive = [
        *[p for p, tok in owners.items() if pid_matches(p, tok)],
        *[p for p, tok in worker_pids.items() if pid_matches(p, tok)],
        *[g for g, (wp, tok) in worker_pgids.items() if pgid_matches(g, wp, tok)],
    ]
    now = utc_now()
    cleaned_stale = 0
    with transaction(db_file) as conn:
        for row in conn.execute(
            "SELECT * FROM task_attempts WHERE task_pk = ? AND status = 'running'",
            (task_pk,),
        ).fetchall():
            if attempt_process_alive(row):
                continue
            conn.execute(
                "UPDATE task_attempts SET status = 'stopped', ended_at = ?, error = COALESCE(NULLIF(error, ''), ?) "
                "WHERE id = ?",
                (now, "stopped by user", row["id"]),
            )
            cleaned_stale += 1
        for lease in conn.execute("SELECT * FROM task_leases WHERE task_pk = ?", (task_pk,)).fetchall():
            if attempt_process_alive(lease):
                continue
            conn.execute("DELETE FROM task_leases WHERE task_pk = ?", (lease["task_pk"],))

    stopped = bool(signaled_owners or signaled_workers or stopped_herdr)
    return {
        "stopped": stopped,
        "signaled_owners": sorted(set(signaled_owners)),
        "signaled_workers": sorted(set(signaled_workers)),
        "stopped_herdr": stopped_herdr,
        "cleaned_stale": cleaned_stale,
        "still_alive": sorted(set(still_alive)),
    }


def stop_external_task_processes(task_pk: int, *, db_file: Path | None = None) -> bool:
    """Terminate live external worker/owner processes for a task (never signaling current process)."""
    res = stop_task_processes(task_pk, db_file=db_file)
    return bool(res["stopped"])
