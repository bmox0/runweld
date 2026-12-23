"""OS-level process identity probing, PID/PGID liveness checks, and safe task process termination."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import signal
import sqlite3
import struct
import subprocess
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
                return status != _DARWIN_SZOMB, f"darwin:{vals[20]}.{vals[21]:06d}"
            if not pid_alive(ipid):
                return False, ""
            # KERN_PROC_PID retains the start time in extern_proc after proc_pidinfo stops reporting a zombie.
            mib = (ctypes.c_int * 4)(1, 14, 1, ipid)
            buf = ctypes.create_string_buffer(1024)
            size = ctypes.c_size_t(len(buf))
            if libc.sysctl(mib, len(mib), buf, ctypes.byref(size), None, 0) == 0 and size.value >= 44:
                sec, usec, status, found_pid = struct.unpack_from("@qi24xB3xi", buf)
                if found_pid == ipid:
                    return status != _DARWIN_SZOMB, f"darwin:{sec}.{usec:06d}"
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
                return state_ch not in ("Z", "X", "x"), f"linux:{fields[19]}"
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
        if pid_alive(worker_pid) and _probe_process_info(worker_pid)[1] != exp:
            return False
    return True


def _row_field(row: dict[str, Any] | sqlite3.Row, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return row[key] if key in row.keys() else default


def check_group_exited(attempt: dict[str, Any] | sqlite3.Row) -> bool:
    pgid = attempt["worker_pgid"]
    if pgid is None:
        return True
    if pgid <= 1:
        return False
    observable = True
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        observable = False
    except OSError:
        return False
    leader = attempt["worker_pid"]
    expected = attempt["worker_start_token"]
    alive, token = _probe_process_info(leader)
    if leader == pgid and expected and token and token != expected:
        return True
    if alive and token:
        return False
    # Unreaped processes keep a group ID but cannot execute work.
    try:
        rows = subprocess.check_output(["ps", "-axo", "pgid=,stat="], text=True, timeout=1).splitlines()
        states = [state for group, state in (row.split() for row in rows) if group == str(pgid)]
        return (observable or bool(states)) and all(state[0] in "ZXx" for state in states)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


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


def list_descendant_processes(
    root_pid: int | None,
    *,
    pgid: int | None = None,
    root_token: str | None = None,
) -> list[dict[str, Any]]:
    """Return live non-zombie child/descendant processes of `root_pid` or other members of `pgid`."""
    rpid = int(root_pid) if root_pid is not None and int(root_pid) > 1 else None
    rpgid = int(pgid) if pgid is not None and int(pgid) > 1 else None
    if rpid is None and rpgid is None:
        return []
    exp_token = str(root_token or "").strip()
    if rpid is not None and exp_token:
        root_ok = pid_matches(rpid, exp_token)
        group_ok = rpgid is not None and pgid_matches(rpgid, rpid, exp_token)
        if not root_ok and not group_ok:
            return []
    try:
        output = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,pgid=,stat=,command="],
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    by_pid: dict[int, dict[str, Any]] = {}
    children_of: dict[int, list[int]] = {}
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            proc_pgid = int(parts[2])
        except ValueError:
            continue
        stat_str = parts[3]
        if not stat_str or stat_str[0] in "ZXx":
            continue
        command = parts[4].strip()
        entry = {"pid": pid, "ppid": ppid, "pgid": proc_pgid, "stat": stat_str, "command": command}
        by_pid[pid] = entry
        children_of.setdefault(ppid, []).append(pid)

    found: dict[int, dict[str, Any]] = {}
    if rpid is not None:
        queue = list(children_of.get(rpid, ()))
        seen: set[int] = {rpid}
        while queue:
            cur = queue.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            if cur in by_pid:
                found[cur] = by_pid[cur]
            queue.extend(children_of.get(cur, ()))
    if rpgid is not None:
        for pid, entry in by_pid.items():
            if pid != rpid and entry["pgid"] == rpgid and pid not in found:
                found[pid] = entry
    return [found[pid] for pid in sorted(found)]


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
    worker_pgids: dict[int, tuple[int | None, str, sqlite3.Row | None]] = {}
    worker_pids: dict[int, str] = {}
    herdr_terminals: set[str] = set()

    targets = """SELECT a.* FROM task_attempts a WHERE a.task_pk = ? AND (a.status = 'running' OR (
                 a.provider = 'shell' AND EXISTS (SELECT 1 FROM resource_slots s WHERE s.attempt_id = a.id)))"""
    with readonly(db_file) as conn:
        lease_rows = conn.execute(
            "SELECT owner_pid, owner_start_token, worker_pid, worker_pgid, worker_start_token, herdr_terminal "
            "FROM task_leases WHERE task_pk = ?",
            (task_pk,),
        ).fetchall()
        att_rows = conn.execute(targets, (task_pk,)).fetchall()

    def group_alive(pgid: int, pid: int | None, token: str, check: sqlite3.Row | None) -> bool:
        return (check is None or not check_group_exited(check)) and pgid_matches(pgid, pid, token)

    def collect_worker(row: sqlite3.Row) -> None:
        wpid, wpgid = row["worker_pid"], row["worker_pgid"]
        wtok = str(row["worker_start_token"] or "")
        check = row if _row_field(row, "provider") == "shell" else None
        if check is not None and (not wtok or wpid is None or wpid != wpgid):
            return
        if wpgid is not None and wpgid != self_pgid and group_alive(wpgid, wpid, wtok, check):
            worker_pgids[wpgid] = (wpid, wtok, check)
        elif wpid is not None and wpid != self_pid and pid_matches(wpid, wtok):
            worker_pids[wpid] = wtok

    for row in (*lease_rows, *att_rows):
        ht = str(_row_field(row, "herdr_terminal", "") or "").strip()
        if ht:
            herdr_terminals.add(ht)
        opid = row["owner_pid"]
        otok = str(_row_field(row, "owner_start_token", "") or "")
        if _row_field(row, "status", "running") == "running" and opid is not None and opid != self_pid and pid_matches(opid, otok):
            owners[int(opid)] = otok
        collect_worker(row)

    signaled_owners: list[int] = []
    signaled_workers: list[int] = []
    stopped_herdr: list[str] = []

    def _any_target_alive() -> bool:
        if any(pid_matches(p, tok) for p, tok in owners.items()):
            return True
        if any(group_alive(g, *identity) for g, identity in worker_pgids.items()):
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
        for row in conn.execute(targets, (task_pk,)).fetchall():
            collect_worker(row)

    for wpgid, identity in list(worker_pgids.items()):
        if group_alive(wpgid, *identity):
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
    for wpgid, identity in list(worker_pgids.items()):
        if group_alive(wpgid, *identity):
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
        *[g for g, identity in worker_pgids.items() if group_alive(g, *identity)],
    ]
    now = utc_now()
    cleaned_stale = 0
    from runweld.state.repos.resource_slots import release_in_tx

    with transaction(db_file) as conn:
        for row in conn.execute(targets, (task_pk,)).fetchall():
            if row["provider"] == "shell":
                if not check_group_exited(row):
                    if row["worker_pgid"] is not None:
                        still_alive.append(row["worker_pgid"])
                    continue
                release_in_tx(conn, row["id"])
            if row["status"] != "running" or (row["provider"] != "shell" and attempt_process_alive(row)):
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
