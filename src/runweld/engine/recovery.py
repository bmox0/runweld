"""Post-timeout and post-interruption diagnostics, safe committed-work recovery, and phase check execution."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from runweld.core.io import atomic_write_text, read_direct_bytes
from runweld.core.models import TaskRef
from runweld.core.phase_checks import assigned_phase_checks
from runweld.core.schema import utc_now
from runweld.engine.results import assignment_scope
from runweld.errors import RunweldError
from runweld.factory.config import redact_secret_text
from runweld.git_ops.verify import (
    changed_files_in_commit,
    current_branch,
    dirty_paths,
    git,
    head_sha,
    is_ancestor,
    path_inside_roots,
    require_on_branch,
)
from runweld.runners.base import RunResult, terminate_process_group
from runweld.state import db
from runweld.state.process import check_group_exited
from runweld.state.store import task_worktree_path

_SHA_RE = re.compile(r"^[a-f0-9]{40}$|^[a-f0-9]{64}$")
_STALL_THRESHOLD_SECONDS = 15.0
_INACTIVITY_THRESHOLD_SECONDS = 600.0
_CHECK_COMMAND_RE = re.compile(
    r"(?:^|[\s/'\"`])("
    r"pytest|py\.test|unittest|scripts/test|scripts/check|"
    r"npm\s+(?:run\s+)?test|pnpm\s+(?:run\s+)?test|yarn\s+test|"
    r"vitest|jest|mocha|cargo\s+(?:test|check|clippy)|go\s+test|"
    r"rspec|phpunit|mvn\s+test|gradle\s+test|"
    r"ruff|pyright|mypy|flake8|eslint|tsc|biome|"
    r"make\s+(?:test|check)|test\s+-[fdes]"
    r")(?:$|[\s'\"`:;])",
    re.IGNORECASE,
)


def _iso_mtime(path: Path) -> tuple[str | None, float | None]:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(), mtime


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        raw = read_direct_bytes(path)
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_check_command(command: str, configured_checks: list[str] | None = None) -> bool:
    """Return True when `command` matches a configured check or a known verification/test command."""
    text = (command or "").strip()
    if not text:
        return False
    norm = " ".join(text.split())
    for check in configured_checks or ():
        c = " ".join(str(check).strip().split())
        if c and (c in norm or norm in c):
            return True
    return bool(_CHECK_COMMAND_RE.search(norm))


def _tail_events(events_path: Path, max_bytes: int = 65536) -> list[dict[str, Any]]:
    try:
        size = events_path.stat().st_size
        with events_path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                handle.readline()
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _extract_event_activity(events_path: Path, configured_checks: list[str] | None = None) -> dict[str, Any]:
    event_at, event_mtime = _iso_mtime(events_path)
    events = _tail_events(events_path)
    last_kind: str | None = None
    last_text = ""
    open_tools: list[tuple[str, str]] = []
    for ev in events:
        kind = str(ev.get("kind") or "").strip()
        text = str(ev.get("text") or ev.get("detail") or "").strip()
        tool_id = str(ev.get("tool_id") or "").strip()
        if kind:
            last_kind = kind
            if text:
                last_text = text[:240]
        if kind == "tool":
            open_tools.append((tool_id, text))
        elif kind == "tool_result":
            if tool_id:
                open_tools = [item for item in open_tools if item[0] != tool_id]
            elif open_tools:
                open_tools.pop()
        elif kind in ("text", "error") and not ev.get("delta") and open_tools and not open_tools[-1][0]:
            open_tools.pop()
    open_tool_text = open_tools[-1][1] if open_tools else None
    open_tool_is_check = bool(open_tool_text and is_check_command(open_tool_text, configured_checks))
    return {
        "event_at": event_at,
        "event_mtime": event_mtime,
        "last_event_kind": last_kind,
        "last_event_text": last_text,
        "open_tool": open_tool_text[:240] if open_tool_text else None,
        "open_tool_is_check": open_tool_is_check,
    }


def inspect_worker_activity(
    worker_dir: Path,
    *,
    configured_checks: list[str] | None = None,
    attempt: dict[str, Any] | None = None,
    shell_attempts: list[dict[str, Any]] | None = None,
    stall_seconds: float = _STALL_THRESHOLD_SECONDS,
    inactivity_seconds: float = _INACTIVITY_THRESHOLD_SECONDS,
    error_code: str = "",
    timed_out: bool = False,
) -> dict[str, Any]:
    """Inspect worker process, child verification/test processes, heartbeat, and last provider event.

    Clearly distinguishes `running_check` vs `stalled_worker` vs `worker_running` vs `exited`.
    """
    now = time.time()
    self_pid = os.getpid()
    ready = _read_json_dict(worker_dir / "ready.json") if worker_dir.is_dir() else None
    provider = _read_json_dict(worker_dir / "provider.json") if worker_dir.is_dir() else None
    heartbeat_path = worker_dir / "heartbeat"
    events_path = worker_dir / "events.jsonl"
    heartbeat_at, heartbeat_mtime = _iso_mtime(heartbeat_path)
    ev_info = _extract_event_activity(events_path, configured_checks=configured_checks)

    worker_alive = False
    provider_alive = False
    descendants: dict[int, dict[str, Any]] = {}
    excluded_pids = {self_pid}
    result_committed = (worker_dir / "result.json").is_file() if worker_dir.is_dir() else False

    if ready and isinstance(ready.get("pid"), int) and ready.get("token"):
        rpid = int(ready["pid"])
        rtok = str(ready["token"])
        excluded_pids.add(rpid)
        if not result_committed and rpid != self_pid and db.pid_matches(rpid, rtok):
            worker_alive = True
            for proc in db.list_descendant_processes(rpid, root_token=rtok):
                descendants[proc["pid"]] = proc

    if provider and isinstance(provider.get("pid"), int) and provider.get("token"):
        ppid = int(provider["pid"])
        ppgid = int(provider["pgid"]) if isinstance(provider.get("pgid"), int) else None
        ptok = str(provider["token"])
        excluded_pids.add(ppid)
        if ppid != self_pid and db.pid_matches(ppid, ptok):
            provider_alive = True
        if ppid != self_pid and (provider_alive or (ppgid and db.pgid_matches(ppgid, ppid, ptok))):
            for proc in db.list_descendant_processes(ppid, pgid=ppgid, root_token=ptok):
                descendants[proc["pid"]] = proc

    if attempt is not None:
        wpid = attempt.get("worker_pid")
        wpgid = attempt.get("worker_pgid")
        wtok = str(attempt.get("worker_start_token") or "")
        if isinstance(wpid, int) and wpid != self_pid and wtok:
            excluded_pids.add(wpid)
            if db.pid_matches(wpid, wtok):
                provider_alive = True
                for proc in db.list_descendant_processes(wpid, pgid=wpgid, root_token=wtok):
                    descendants[proc["pid"]] = proc
            elif isinstance(wpgid, int) and db.pgid_matches(wpgid, wpid, wtok):
                for proc in db.list_descendant_processes(wpid, pgid=wpgid, root_token=wtok):
                    descendants[proc["pid"]] = proc

    child_procs = [proc for pid, proc in sorted(descendants.items()) if pid not in excluded_pids]
    running_checks: list[dict[str, Any]] = []
    for proc in child_procs:
        cmd = str(proc.get("command") or "")
        if is_check_command(cmd, configured_checks) or ev_info["open_tool_is_check"]:
            running_checks.append({
                "pid": proc["pid"],
                "pgid": proc["pgid"],
                "command": cmd[:240],
                "source": "child_process",
            })

    for sh in shell_attempts or ():
        if sh.get("provider") == "shell" and sh.get("status") == "running" and not check_group_exited(sh):
            running_checks.append({
                "pid": sh.get("worker_pid"),
                "pgid": sh.get("worker_pgid"),
                "command": str(sh.get("model") or sh.get("subkey") or "shell check")[:240],
                "source": "shell_attempt",
                "attempt_id": sh.get("id"),
            })

    heartbeat_stale = heartbeat_mtime is not None and (now - heartbeat_mtime) > stall_seconds
    inactivity_stale = ev_info["event_mtime"] is not None and (now - ev_info["event_mtime"]) > inactivity_seconds

    if running_checks:
        first_cmd = running_checks[0]["command"]
        state = "running_check"
        wait_reason = "running_check"
        detail = f"Running test/check ({first_cmd})"
    elif worker_alive or provider_alive:
        if heartbeat_stale or inactivity_stale or error_code in ("worker-stalled", "worker-inactive") or timed_out:
            state = "stalled_worker"
            wait_reason = "stalled_worker"
            if heartbeat_stale:
                detail = f"Stalled worker (heartbeat stopped; last heartbeat {heartbeat_at})"
            else:
                detail = f"Stalled worker (no provider activity; last event {ev_info['event_at'] or 'none'})"
        else:
            state = "worker_running"
            wait_reason = "worker_running"
            detail = "Worker process is running"
    else:
        state = "exited"
        wait_reason = "worker_exited"
        detail = "Worker process has exited"

    if attempt is not None and attempt.get("status") == "stopped" and "stopped by user" in str(attempt.get("error") or "").lower():
        interrupted_during = "stopped"
    elif state == "running_check" or error_code == "worker-check-running" or ev_info["open_tool_is_check"]:
        interrupted_during = "running_check"
    elif state == "stalled_worker" or error_code in ("worker-stalled", "worker-inactive"):
        interrupted_during = "stalled_worker"
    elif timed_out:
        interrupted_during = "timeout"
    else:
        interrupted_during = "interrupted"

    return {
        "process": {
            "worker_alive": worker_alive,
            "provider_alive": provider_alive,
            "running_checks": running_checks,
            "state": state,
            "wait_reason": wait_reason,
            "detail": detail,
        },
        "last_activity": {
            "heartbeat_at": heartbeat_at,
            "event_at": ev_info["event_at"],
            "last_event_kind": ev_info["last_event_kind"],
            "last_event_text": ev_info["last_event_text"],
            "open_tool": ev_info["open_tool"],
            "open_tool_is_check": ev_info["open_tool_is_check"],
            "interrupted_during": interrupted_during,
        },
        "events_path": str(events_path) if events_path.is_file() else None,
    }


def recovery_checks_path(task_ref: TaskRef, attempt_id: int) -> Path:
    return task_ref.task_dir / "logs" / f"attempt-{int(attempt_id)}.recovery-checks.json"


def read_recovery_checks(task_ref: TaskRef, attempt_id: int, head: str) -> dict[str, dict[str, Any]]:
    """Return persisted local recovery check outcomes bound to `head` for `attempt_id`."""
    data = _read_json_dict(recovery_checks_path(task_ref, attempt_id))
    if not data or data.get("head") != head:
        return {}
    checks = data.get("checks")
    return dict(checks) if isinstance(checks, dict) else {}


def record_recovery_check(
    task_ref: TaskRef,
    attempt_id: int,
    head: str,
    cmd: str,
    entry: dict[str, Any],
) -> None:
    """Persist one recovery check outcome atomically, scoped strictly to `head`."""
    path = recovery_checks_path(task_ref, attempt_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    current = read_recovery_checks(task_ref, attempt_id, head)
    current[cmd] = entry
    atomic_write_text(
        path,
        json.dumps({"attempt_id": int(attempt_id), "head": head, "updated_at": utc_now(), "checks": current}) + "\n",
        mode=0o600,
    )


def _commit_parent_count(tree: Path, sha: str) -> int:
    proc = git("rev-list", "--parents", "-n", "1", sha, cwd=tree, check=False)
    if proc.returncode != 0:
        return 0
    parts = proc.stdout.strip().split()
    return max(0, len(parts) - 1)


def _commit_subjects(tree: Path, commits: list[str]) -> list[str]:
    subjects: list[str] = []
    for sha in commits:
        proc = git("show", "-s", "--format=%s", sha, cwd=tree, check=False)
        if proc.returncode == 0:
            subj = proc.stdout.strip()
            if subj:
                subjects.append(subj)
    return subjects


def _infer_commits_between(tree: Path, before_head: str, current_head: str) -> list[str]:
    proc = git("rev-list", "--reverse", f"{before_head}..{current_head}", cwd=tree, check=False)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _phase_number_from_subkey(subkey: str) -> int | None:
    m = re.fullmatch(r"phase-(\d+)(?:-repair-\d+)?", str(subkey or ""))
    return int(m.group(1)) if m else None


def _redact_obj(task_ref: TaskRef, value: Any) -> Any:
    if isinstance(value, str):
        return redact_secret_text(task_ref.project, value)
    if isinstance(value, list):
        return [_redact_obj(task_ref, item) for item in value]
    if isinstance(value, dict):
        return {k: _redact_obj(task_ref, v) for k, v in value.items()}
    return value


def inspect_attempt_recovery(
    task_ref: TaskRef,
    st: dict[str, Any],
    attempt: dict[str, Any],
    *,
    tree: Path | None = None,
    branch: str | None = None,
    is_isolated: bool = False,
    configured_checks: list[str] | None = None,
    run_result: RunResult | None = None,
    output_head: str = "",
    error_code: str = "",
    error_message: str = "",
    allow_retry_failed_checks: bool = False,
) -> dict[str, Any]:
    """Produce structured post-timeout / post-interruption diagnostics and select Branch A, B, or C."""
    raw_meta: dict[str, Any] = {}
    with suppress(ValueError, TypeError):
        parsed_meta = json.loads(attempt.get("assignment_json") or "{}")
        if isinstance(parsed_meta, dict):
            raw_meta = parsed_meta
    schema = str(raw_meta.get("schema") or "")
    meta_subkey = str(raw_meta.get("subkey") or attempt.get("subkey") or "")
    before_head = str(raw_meta.get("before_head") or "")

    eff_tree = tree
    eff_branch = branch
    eff_isolated = is_isolated
    if eff_tree is None:
        if isinstance(raw_meta.get("worktree"), str) and raw_meta.get("worktree"):
            eff_tree = Path(raw_meta["worktree"])
            eff_isolated = True
        else:
            eff_tree = task_worktree_path(task_ref, st)
    if eff_branch is None:
        if isinstance(raw_meta.get("branch"), str) and raw_meta.get("branch"):
            eff_branch = str(raw_meta["branch"])
        else:
            eff_branch = str(st.get("branch") or "")

    phase_n = _phase_number_from_subkey(meta_subkey) if schema == "implementer_phase" else None
    phase_obj = (
        next((p for p in (st.get("plan") or {}).get("phases") or [] if p.get("n") == phase_n), None)
        if phase_n is not None
        else None
    )
    allowed_roots: list[str] = []
    if phase_obj is not None:
        allowed_roots = list(phase_obj.get("territory") or []) + list(phase_obj.get("grants") or [])

    assigned_checks: list[str] = list(configured_checks or [])
    if not assigned_checks and phase_n is not None:
        assigned_checks = list(assigned_phase_checks(st.get("run") or {}, phase_n))
    checks_cfg = (st.get("run") or {}).get("checks") or {}
    all_known_checks = list(dict.fromkeys([
        *assigned_checks,
        *list(checks_cfg.get("phase") or []),
        *list(checks_cfg.get("full") or []),
        *list(checks_cfg.get("required") or []),
    ]))

    worker_dir = task_ref.task_dir.resolve() / "logs" / f"attempt-{int(attempt['id'])}.worker"
    worker_result_file = worker_dir / "result.json"
    worker_result_raw = _read_json_dict(worker_result_file) if worker_result_file.is_file() else None
    worker_result_ok = worker_result_raw.get("ok") if isinstance(worker_result_raw, dict) else None
    worker_timed_out = bool(
        (run_result is not None and run_result.timed_out)
        or (isinstance(worker_result_raw, dict) and worker_result_raw.get("timed_out") is True)
        or ("timed out" in str(attempt.get("error") or error_message).lower())
    )

    all_attempts = db.list_attempts(task_ref.pk)
    shell_attempts = [a for a in all_attempts if a.get("provider") == "shell" and a.get("status") == "running"]
    activity = inspect_worker_activity(
        worker_dir,
        configured_checks=all_known_checks,
        attempt=attempt,
        shell_attempts=shell_attempts,
        error_code=error_code,
        timed_out=worker_timed_out,
    )

    explicit_user_stop = (
        attempt.get("status") == "stopped"
        and "stopped by user" in str(attempt.get("error") or "").lower()
    )

    existing_result: dict[str, Any] = {}
    with suppress(ValueError, TypeError):
        loaded_res = json.loads(attempt.get("result_json") or "{}")
        if isinstance(loaded_res, dict):
            existing_result = loaded_res
    has_validated_result = bool(
        attempt.get("status") == "done"
        and existing_result
        and bool(attempt.get("result_head"))
    )
    has_repair_errors = bool(existing_result.get("repair_errors"))
    applied = bool(attempt.get("applied_at"))

    recorded_output_head = (
        output_head
        or (str(worker_result_raw.get("output_head") or "") if isinstance(worker_result_raw, dict) else "")
        or str(attempt.get("result_head") or "")
    )

    tree_exists = eff_tree.is_dir()
    actual_branch = current_branch(eff_tree) if tree_exists else None
    on_expected_branch = bool(tree_exists and actual_branch == eff_branch)
    current_head = ""
    dirty: list[str] = []
    if tree_exists:
        with suppress(RunweldError):
            current_head = head_sha(eff_tree)
        with suppress(RunweldError):
            dirty = dirty_paths(eff_tree)

    before_is_ancestor = bool(
        tree_exists and _SHA_RE.fullmatch(before_head) and _SHA_RE.fullmatch(current_head)
        and is_ancestor(eff_tree, before_head, current_head)
    )
    head_rewritten = bool(
        tree_exists and _SHA_RE.fullmatch(before_head) and _SHA_RE.fullmatch(current_head)
        and not before_is_ancestor
    )
    new_commits = (
        _infer_commits_between(eff_tree, before_head, current_head)
        if before_is_ancestor and before_head != current_head
        else []
    )

    changed_files_set: set[str] = set()
    out_of_territory: list[str] = []
    foreign_commits: list[str] = []
    for sha in new_commits:
        parents = _commit_parent_count(eff_tree, sha)
        files = changed_files_in_commit(eff_tree, sha) if tree_exists else []
        changed_files_set.update(files)
        if parents > 1 or not files:
            foreign_commits.append(sha)
        if schema == "implementer_phase" and allowed_roots:
            outside = [f for f in files if not path_inside_roots(f, allowed_roots)]
            if outside:
                out_of_territory.extend(outside)
                if sha not in foreign_commits:
                    foreign_commits.append(sha)
    out_of_territory = sorted(set(out_of_territory))
    changed_files = sorted(changed_files_set)

    # Check recovery check ledger for current_head
    recorded_checks: dict[str, str] = {}
    if current_head:
        ledger = read_recovery_checks(task_ref, int(attempt["id"]), current_head)
        for cmd, entry in ledger.items():
            if isinstance(entry, dict):
                if entry.get("passed") is True:
                    recorded_checks[cmd] = "passed"
                elif entry.get("exit_code") is not None:
                    recorded_checks[cmd] = f"failed: exit {entry['exit_code']}"
    missing_checks = [cmd for cmd in assigned_checks if recorded_checks.get(cmd) != "passed"]

    # Check scope & prior failed recovery checks
    scope_matches = False
    if raw_meta.get("version") == 11 and schema and meta_subkey:
        try:
            scope_matches = assignment_scope(task_ref, st, schema, meta_subkey) == raw_meta.get("scope")
        except RunweldError:
            scope_matches = False
    if scope_matches and eff_isolated:
        scope_matches = (
            raw_meta.get("worktree") == str(eff_tree.resolve())
            and raw_meta.get("branch") == eff_branch
        )

    prior_check_failure = existing_result.get("recovery_check_failed")
    prior_check_failed_same_head = bool(
        isinstance(prior_check_failure, dict)
        and prior_check_failure.get("head") == current_head
        and current_head
        and not allow_retry_failed_checks
    )

    # Evaluate Branch A / B / C decision
    block_reasons: list[str] = []
    if has_validated_result or (worker_result_file.is_file() and worker_result_ok is True):
        branch_decision = "apply_saved_result"
    else:
        if explicit_user_stop:
            block_reasons.append("attempt was explicitly stopped by user (never auto-resumed)")
        if activity["process"]["state"] == "running_check":
            block_reasons.append(f"verification/test check is still running ({activity['process']['detail']})")
        elif activity["process"]["worker_alive"] or activity["process"]["provider_alive"]:
            block_reasons.append(f"worker process is still alive ({activity['process']['detail']})")
        if not scope_matches:
            block_reasons.append("assignment scope, branch, or approved plan inputs changed")
        if not on_expected_branch:
            block_reasons.append(f"worktree is on branch {actual_branch!r}, expected {eff_branch!r}")
        if dirty:
            block_reasons.append(f"worktree has uncommitted changes ({', '.join(dirty[:5])})")
        if head_rewritten:
            block_reasons.append(
                f"HEAD was rewritten externally ({before_head[:12]} is not an ancestor of {current_head[:12]})"
            )
        if _SHA_RE.fullmatch(recorded_output_head) and current_head and current_head != recorded_output_head:
            block_reasons.append(
                f"HEAD changed externally after worker exited (worker recorded {recorded_output_head[:12]}, "
                f"found {current_head[:12]})"
            )
        if not new_commits and not head_rewritten:
            block_reasons.append("no new commits were produced on the branch")
        if out_of_territory:
            block_reasons.append(
                f"commits touched file(s) outside approved phase territory ({', '.join(out_of_territory[:5])})"
            )
        elif foreign_commits:
            block_reasons.append(
                f"foreign or empty/merge commit(s) detected ({', '.join(c[:12] for c in foreign_commits[:5])})"
            )
        if schema != "implementer_phase":
            block_reasons.append(f"automatic committed-work recovery applies only to build phases (schema `{schema or 'unknown'}`)")
        elif phase_obj is None or phase_obj.get("status") == "done" or phase_obj.get("report"):
            block_reasons.append("phase is already closed or no longer active")
        if has_repair_errors:
            block_reasons.append("attempt returned invalid structured output awaiting repair/inspection")
        if prior_check_failed_same_head:
            failed_cmd = str(prior_check_failure.get("cmd") or "phase check")
            failed_code = prior_check_failure.get("exit_code")
            block_reasons.append(
                f"recovery phase check `{failed_cmd}` already failed on {current_head[:12]} (exit {failed_code})"
            )
        if not assigned_checks and schema == "implementer_phase":
            block_reasons.append("phase has no pre-configured local checks for automatic timeout recovery")

        branch_decision = "recover_committed_work" if not block_reasons else "block_for_owner"

    # Build actionable owner options
    tid = task_ref.task_id
    log_path = str(attempt.get("log_path") or (task_ref.task_dir / "logs" / f"attempt-{attempt['id']}.log"))
    owner_options: list[str] = []
    if activity["process"]["state"] == "running_check":
        owner_options.append(
            f"Wait for the running test/check to finish or stop it with `runweld stop {tid}`"
        )
    elif activity["process"]["state"] == "stalled_worker":
        owner_options.append(
            f"Inspect the stalled worker terminal or stop it with `runweld stop {tid}` before resuming"
        )
    if new_commits:
        short_shas = ", ".join(c[:12] for c in new_commits[:5])
        owner_options.append(
            f"Inspect preserved commit(s) ({len(new_commits)}: {short_shas}) in `{eff_tree}` (`git log {before_head[:12]}..HEAD`)"
            if before_head
            else f"Inspect preserved commit(s) ({len(new_commits)}: {short_shas}) in `{eff_tree}`"
        )
    if dirty:
        owner_options.append(
            f"Review uncommitted files ({', '.join(dirty[:5])}) in `{eff_tree}`: commit completed work or discard leftovers"
        )
    if head_rewritten or (_SHA_RE.fullmatch(recorded_output_head) and current_head and current_head != recorded_output_head):
        owner_options.append(
            f"Reconcile external HEAD change on `{eff_branch}` in `{eff_tree}` before resuming"
        )
    if out_of_territory and phase_n is not None:
        sample = out_of_territory[0]
        owner_options.append(
            f"Grant out-of-territory path (`runweld build grant {phase_n} {sample} {tid}`) or revert edits to {', '.join(out_of_territory[:5])}"
        )
    if missing_checks:
        owner_options.append(f"Verify missing local phase check(s): {', '.join(missing_checks)}")
    owner_options.append(f"Inspect attempt log at `{log_path}`")
    if activity["events_path"]:
        owner_options.append(f"Inspect provider event log at `{activity['events_path']}`")
    if explicit_user_stop:
        owner_options.append(
            f"Stopped by user — inspect preserved work and explicitly resume with `runweld run {tid} --clear-blocker`"
        )
    elif activity["process"]["state"] == "exited":
        owner_options.append(f"After inspecting, resume with `runweld run {tid} --clear-blocker`")

    diag = {
        "attempt_id": int(attempt["id"]),
        "stage": str(attempt.get("stage") or ""),
        "subkey": str(attempt.get("subkey") or ""),
        "role": str(attempt.get("role") or ""),
        "schema": schema,
        "attempt_status": str(attempt.get("status") or ""),
        "explicit_user_stop": explicit_user_stop,
        "process": activity["process"],
        "last_activity": activity["last_activity"],
        "git": {
            "worktree": str(eff_tree),
            "branch": eff_branch,
            "on_expected_branch": on_expected_branch,
            "before_head": before_head,
            "current_head": current_head,
            "before_is_ancestor": before_is_ancestor,
            "new_commits": new_commits,
            "dirty_paths": dirty,
            "changed_files": changed_files,
            "out_of_territory_files": out_of_territory,
            "foreign_commits": foreign_commits,
            "head_rewritten": head_rewritten,
        },
        "saved_result": {
            "has_validated_result": has_validated_result,
            "has_worker_result_file": worker_result_file.is_file(),
            "worker_result_ok": worker_result_ok,
            "worker_timed_out": worker_timed_out,
            "result_head": recorded_output_head,
            "applied": applied,
        },
        "phase_checks": {
            "assigned": assigned_checks,
            "recorded": recorded_checks,
            "missing": missing_checks,
        },
        "log_path": log_path,
        "events_path": activity["events_path"],
        "branch_decision": branch_decision,
        "block_reasons": block_reasons,
        "owner_options": owner_options,
    }
    return _redact_obj(task_ref, diag)


def format_recovery_block_detail(diag: dict[str, Any], *, base_detail: str = "") -> str:
    """Format a concise, actionable human-readable summary from structured recovery diagnostics."""
    parts: list[str] = []
    if base_detail:
        parts.append(base_detail.rstrip("."))
    proc = diag.get("process") or {}
    act = diag.get("last_activity") or {}
    git_info = diag.get("git") or {}
    checks = diag.get("phase_checks") or {}

    if proc.get("state") == "running_check":
        parts.append(f"process: {proc.get('detail')}")
    elif proc.get("state") == "stalled_worker":
        parts.append(f"process: {proc.get('detail')}")
    elif act.get("interrupted_during") == "running_check":
        tool = act.get("open_tool") or "test/check"
        parts.append(f"interrupted during running test/check ({tool})")
    elif act.get("interrupted_during") == "stalled_worker":
        parts.append("interrupted due to stalled worker")

    if act.get("event_at"):
        parts.append(f"last activity {act['event_at']}")
    elif act.get("heartbeat_at"):
        parts.append(f"last heartbeat {act['heartbeat_at']}")

    new_commits = git_info.get("new_commits") or []
    if new_commits:
        shas = ", ".join(c[:12] for c in new_commits[:4])
        parts.append(f"preserved {len(new_commits)} commit(s): {shas}")
    dirty = git_info.get("dirty_paths") or []
    if dirty:
        parts.append(f"uncommitted changes: {', '.join(dirty[:5])}")
    out_terr = git_info.get("out_of_territory_files") or []
    if out_terr:
        parts.append(f"out-of-territory edits: {', '.join(out_terr[:5])}")
    if git_info.get("head_rewritten"):
        parts.append("HEAD rewritten externally")
    missing = checks.get("missing") or []
    if missing:
        parts.append(f"missing phase check(s): {', '.join(missing[:3])}")
    reasons = [r for r in (diag.get("block_reasons") or []) if r]
    if reasons and not any(r in " ; ".join(parts) for r in reasons[:2]):
        parts.append("; ".join(reasons[:2]))
    return ". ".join(p for p in parts if p)


async def run_phase_recovery_checks(
    task_ref: TaskRef,
    attempt: dict[str, Any],
    *,
    tree: Path,
    branch: str,
    head: str,
    missing_checks: list[str],
    env: dict[str, str],
    cancel_event: asyncio.Event | None = None,
    timeout_seconds: float = 600.0,
) -> tuple[bool, dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Execute only the missing local phase checks against `head` in `tree`, persisting each outcome."""
    from runweld.engine.task_terminal import append_task_timeline

    attempt_id = int(attempt["id"])
    logs_dir = task_ref.task_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    outcomes = read_recovery_checks(task_ref, attempt_id, head)

    for idx, cmd in enumerate(missing_checks, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        require_on_branch(tree, branch)
        if head_sha(tree) != head:
            raise RunweldError(
                "attempt-recovery-blocked",
                f"worktree HEAD changed before running recovery check `{cmd}` (expected {head[:12]})",
            )
        if dirty_paths(tree):
            raise RunweldError(
                "attempt-recovery-blocked",
                f"worktree became dirty before running recovery check `{cmd}`",
            )

        log_path = logs_dir / f"attempt-{attempt_id}-recovery-check-{idx}.log"
        append_task_timeline(
            task_ref,
            {
                "kind": "check.started",
                "attempt_id": attempt_id,
                "cmd": cmd,
                "head": head[:12],
                "recovery": True,
                "msg": f"Recovery check: {cmd}",
            },
        )

        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(tree),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )

        timed_out = False
        cancelled = False
        communicate_task = asyncio.create_task(proc.communicate())
        cancel_task: asyncio.Task[bool] | None = (
            asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        )
        try:
            wait_set = {communicate_task} | ({cancel_task} if cancel_task is not None else set())
            done, _ = await asyncio.wait(wait_set, timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                timed_out = True
                await terminate_process_group(proc)
                out_bytes, _ = await communicate_task
            elif cancel_task is not None and cancel_task in done:
                cancelled = True
                await terminate_process_group(proc)
                with suppress(Exception):
                    await communicate_task
                raise asyncio.CancelledError
            else:
                out_bytes, _ = await communicate_task
        finally:
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cancel_task

        if cancelled:
            raise asyncio.CancelledError

        raw_out = (out_bytes or b"").decode("utf-8", "replace")
        safe_out = redact_secret_text(task_ref.project, raw_out)
        code = 124 if timed_out else int(proc.returncode or 0)
        atomic_write_text(
            log_path,
            f"$ {cmd}\nhead: {head}\nexit: {code}\n\n{safe_out}",
            mode=0o644,
        )

        # Verify check did not mutate HEAD or leave uncommitted tracked/untracked files.
        require_on_branch(tree, branch)
        if head_sha(tree) != head:
            raise RunweldError(
                "attempt-recovery-blocked",
                f"recovery check `{cmd}` mutated HEAD (expected {head[:12]}, got {head_sha(tree)[:12]})",
            )
        post_dirty = dirty_paths(tree)
        if post_dirty:
            raise RunweldError(
                "attempt-recovery-blocked",
                f"recovery check `{cmd}` left uncommitted files ({', '.join(post_dirty[:5])}); inspect `{log_path}`",
            )

        tail = "\n".join(safe_out.strip().splitlines()[-8:])[:400]
        entry: dict[str, Any] = {
            "cmd": cmd,
            "head": head,
            "exit_code": code,
            "passed": code == 0 and not timed_out,
            "timed_out": timed_out,
            "log_path": str(log_path),
            "output_tail": tail,
            "finished_at": utc_now(),
        }
        record_recovery_check(task_ref, attempt_id, head, cmd, entry)
        outcomes[cmd] = entry

        append_task_timeline(
            task_ref,
            {
                "kind": "check.finished",
                "attempt_id": attempt_id,
                "cmd": cmd,
                "head": head[:12],
                "exit_code": code,
                "ok": bool(entry["passed"]),
                "recovery": True,
                "msg": f"Recovery check {'passed' if entry['passed'] else f'failed (exit {code})'}: {cmd}",
            },
        )
        if not entry["passed"]:
            return False, outcomes, entry

    return True, outcomes, None


def synthesize_recovered_phase_payload(
    tree: Path,
    commits: list[str],
    assigned_checks: list[str],
) -> dict[str, Any]:
    """Synthesize a valid `implementer_phase` payload from verified committed work and passed local checks."""
    subjects = _commit_subjects(tree, commits)
    if subjects:
        became = "; ".join(subjects)[:360]
    else:
        became = f"Recovered committed phase changes ({', '.join(c[:12] for c in commits[:3])})"
    return {
        "status": "done",
        "became": became,
        "commits": list(commits),
        "checks": {cmd: "passed" for cmd in assigned_checks},
        "interfaces": None,
        "decisions": [],
    }
