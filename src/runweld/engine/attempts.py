"""Worker attempt execution, structured validation/repair, blockers, and shell checks."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable

from runweld.core.fault_classifier import REVIEW_CHECK_BLOCKER_REASONS, classify_check_failure
from runweld.core.io import atomic_write_text, read_direct_bytes_bounded, read_task_text, sha256_text
from runweld.core.machine import attempt_round_number, record_history
from runweld.core.models import TaskRef
from runweld.core.schema import resolve_role_executor, utc_now
from runweld.core.structured import (
    StructuredValidationError,
    extract_json_object,
    format_repair_prompt,
    summarize_structured_result,
    validate_planner_turn,
)
from runweld.engine.results import (
    apply_result,
    assignment_scope,
    attempt_assignment,
    check_result_revision,
    planner_artifacts,
    recovery_error,
    result_payload,
)
from runweld.engine.sessions import prior_session, save_session_record, session_record
from runweld.errors import RunweldError
from runweld.factory.config import read_local_secrets, redact_secret_text
from runweld.git_ops.land_finish import check_branch_divergence
from runweld.git_ops.verify import (
    dirty_paths,
    git,
    git_common_dir,
    head_sha,
    is_ancestor,
    require_on_branch,
    resolve_commit,
)
from runweld.guides.loader import package_repo_root
from runweld.runners import RunEvent, RunnerRegistry, RunRequest, RunResult
from runweld.runners.base import clean_subprocess_env, resolve_binary
from runweld.state import db
from runweld.state.repos import resource_slots
from runweld.state.store import (
    effective_task_run,
    executor_selection,
    load_state,
    mutate_state,
    task_worktree_path,
)
from runweld.workflow.build import require_round_limit_verdict, start_feedback_round
from runweld.workflow.review import build_check_equivalence_context, record_check_reuse

def guard_branch_divergence(
    orchestrator: Any,
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    stage: str,
    subkey: str,
    tree: Path,
) -> bool:
    """Check target branch divergence before expensive stages; block or emit non-blocking warning.

    Returns True when execution must stop (`waiting_human`), False when execution may continue.
    """
    fin_cfg = (st.get("run") or {}).get("finish") or {}
    fin_how = str(fin_cfg.get("how") or "ff-only")
    fin_target = str(fin_cfg.get("target") or "main")
    div = check_branch_divergence(
        task_ref.project.checkout,
        tree,
        base=str(st.get("base") or ""),
        branch=str(st.get("branch") or ""),
        target=fin_target,
        how=fin_how,
    )
    if div["blocks"]:
        tid = task_ref.task_id
        reason_text = str(div.get("reason") or f"Target branch `{fin_target}` diverged from `{st['branch']}`")
        next_text = str(
            div.get("next_step")
            or f"Sync `{st['branch']}` with `{fin_target}` and re-run affected checks, review, and verification."
        )
        question = (
            f"{reason_text}. {next_text} "
            f'Use `runweld build round start {tid} --conflict "Sync with {fin_target}"` '
            f"or sync manually and run `runweld run {tid} --clear-blocker`."
        )
        orchestrator._record_blocker(
            task_ref,
            stage=stage,
            subkey=subkey,
            parsed={
                "reason": "branch_diverged",
                "question": question,
                "paths": list(div.get("conflict_files") or div.get("overlapping_files") or []),
                "divergence": div,
            },
            attempt_id=None,
        )
        return True

    if div.get("warning"):
        warn_key = (task_ref.full_id, stage, div.get("target_head"), div.get("task_head"))
        seen = getattr(orchestrator, "_divergence_warnings_emitted", None)
        if seen is None:
            seen = set()
            orchestrator._divergence_warnings_emitted = seen
        if warn_key not in seen:
            seen.add(warn_key)
            emit_fn = getattr(orchestrator, "_emit", None)
            if callable(emit_fn):
                emit_fn(
                    "branch.divergence_warning",
                    {
                        "task_uid": task_ref.full_id,
                        "task_id": task_ref.task_id,
                        "stage": stage,
                        "subkey": subkey,
                        "divergence": div,
                    },
                )
            from runweld.engine.task_terminal import append_task_timeline

            append_task_timeline(
                task_ref,
                {
                    "kind": "branch.divergence_warning",
                    "stage": stage,
                    "subkey": subkey,
                    "msg": str(div["warning"]),
                },
            )
    return False


StructuredValidator = Callable[[dict[str, Any], str], dict[str, Any]]
PostCheckFn = Callable[[dict[str, Any], str, str], list[str]]


def require_executor_selection(state: dict[str, Any], run_cfg: dict[str, Any]) -> str:
    selection = executor_selection(state, run_cfg)
    if selection["state"] != "selected":
        raise RunweldError("executor-selection-required", "Confirm the executor assignments before launching workers")
    return selection["revision"]


def _worktree_git_writable_dirs(tree: Path) -> list[str]:
    """Return Git metadata directories required for `git commit`/`rebase` inside a linked worktree."""
    if not tree.is_dir():
        return []
    dirs: list[str] = []
    try:
        common = git_common_dir(tree).resolve()
        if common.is_dir():
            dirs.append(str(common))
    except RunweldError:
        pass
    proc = git("rev-parse", "--git-dir", cwd=tree, check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        raw_gd = Path(proc.stdout.strip())
        gd = (raw_gd if raw_gd.is_absolute() else (tree / raw_gd)).resolve()
        if gd.is_dir() and str(gd) not in dirs:
            dirs.append(str(gd))
    return dirs


def _check_attempt_revision(
    task_ref: TaskRef,
    attempt: dict[str, Any],
    output_head: str,
    *,
    tree: Path,
    branch: str,
    is_isolated: bool,
    registry: RunnerRegistry,
) -> None:
    if not is_isolated:
        check_result_revision(task_ref, attempt, output_head, registry=registry)
        return
    st = load_state(task_ref)
    meta = attempt_assignment(attempt)
    if assignment_scope(task_ref, st, meta["schema"], meta["subkey"]) != meta["scope"]:
        raise recovery_error(attempt, "the assignment or its approved inputs changed")
    require_on_branch(tree, branch)
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", output_head):
        raise recovery_error(attempt, "the worker did not record its resulting revision")
    current_head = head_sha(tree)
    eligible = is_ancestor(tree, meta["before_head"], output_head) and is_ancestor(tree, output_head, current_head)
    if not eligible:
        raise recovery_error(attempt, f"expected revision {output_head[:12]}, found {current_head[:12]}")


def _load_done_attempt_result(
    task_ref: TaskRef,
    attempt: dict[str, Any],
    *,
    tree: Path,
    branch: str,
    is_isolated: bool,
    registry: RunnerRegistry,
) -> dict[str, Any]:
    if not is_isolated:
        return result_payload(task_ref, attempt, registry=registry)
    try:
        parsed = json.loads(attempt["result_json"])
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not parsed:
        raise recovery_error(attempt, "the previous attempt has no validated result")
    if parsed.get("_integrated_head") == attempt.get("result_head") and attempt.get("result_head"):
        return result_payload(task_ref, attempt, registry=registry)
    _check_attempt_revision(
        task_ref,
        attempt,
        attempt["result_head"],
        tree=tree,
        branch=branch,
        is_isolated=True,
        registry=registry,
    )
    return parsed


class AttemptMixin:
    """Mixin providing subprocess CLI, agent worker attempts, structured validation, blockers, and shell checks."""

    def _extract_json_object(self, text: str) -> dict[str, Any] | None:
        return extract_json_object(text)

    def _bin_runweld(self) -> str:
        return str((package_repo_root() / "bin" / "runweld").resolve())

    def _runner_env(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        run_cfg: dict[str, Any] | None = None,
        worktree_override: Path | None = None,
    ) -> dict[str, str]:
        bin_dir = str((package_repo_root() / "bin").resolve())
        cur_path = os.environ.get("PATH", "")
        path_val = f"{bin_dir}:{cur_path}" if bin_dir not in cur_path.split(":") else cur_path
        secrets = read_local_secrets(task_ref.project)
        local_env = secrets.get("env") if isinstance(secrets.get("env"), dict) else {}
        alloc = st.get("alloc") or {}
        runtime = (st["run"] if run_cfg is None else run_cfg).get("runtime") or {}
        effective_tree = worktree_override or task_worktree_path(task_ref, st)
        env = {
            **{str(k): str(v) for k, v in local_env.items() if str(v) != ""},
            "PATH": path_val,
            "RUNWELD_PROJECT_KEY": task_ref.project.key,
            "RUNWELD_TASK_ID": task_ref.task_id,
            "RUNWELD_TASK_PATH": str(task_ref.task_dir),
            "RUNWELD_WORKTREE": str(effective_tree),
        }
        if alloc.get("port") is not None and runtime.get("port"):
            env["RUNWELD_PORT"] = str(alloc["port"])
        else:
            env.pop("RUNWELD_PORT", None)
        if alloc.get("data_dir") and runtime.get("data_dir"):
            env["RUNWELD_DATA_DIR"] = str(alloc["data_dir"])
        else:
            env.pop("RUNWELD_DATA_DIR", None)
        if os.environ.get("RUNWELD_STATE_DIR"):
            env["RUNWELD_STATE_DIR"] = os.environ["RUNWELD_STATE_DIR"]
        return env

    async def _run_cli(
        self,
        args: list[str],
        *,
        cwd: Path,
        env_extra: dict[str, str] | None = None,
        check: bool = True,
    ) -> tuple[int, str, str]:
        env = clean_subprocess_env(env_extra)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            self._bin_runweld(),
            *args,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        out_b, err_b = await proc.communicate()
        stdout = out_b.decode("utf-8", "replace")
        stderr = err_b.decode("utf-8", "replace")
        code = int(proc.returncode or 0)
        if check and code != 0:
            raise RunweldError(
                "orchestrator-cli-failed",
                f"runweld {' '.join(args)} failed (exit {code}): {(stderr or stdout).strip()[:400]}",
            )
        return code, stdout, stderr

    @contextmanager
    def _dispatch_permit(self, task_ref: TaskRef) -> Iterator[None]:
        if self.owner_kind != "supervisor":
            yield
            return
        from runweld.engine.supervisor import DaemonPaused, dispatch_permit

        try:
            with dispatch_permit(task_ref):
                yield
        except DaemonPaused:
            self._paused_dispatch.add(task_ref.full_id)
            raise

    async def _run_agent_attempt(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        stage: str,
        subkey: str,
        role: str,
        prompt: str,
        system_prompt: str = "",
        read_only: bool = False,
        full_access: bool | None = None,
        extra_add_dirs: list[str] | None = None,
        cycle_id: int = 1,
        resume_session: str | None = None,
        cancel_event: asyncio.Event | None = None,
        result_assignment: dict[str, Any],
        prior: dict[str, Any] | None = None,
        worktree_override: Path | None = None,
    ) -> tuple[dict[str, Any], RunResult]:
        tree = worktree_override or task_worktree_path(task_ref, st)
        cwd = tree if tree.is_dir() else task_ref.project.checkout
        record = None
        if prior is not None:
            attempt = {**prior, "recovered": True}
            req = RunRequest(
                prompt="",
                cwd=cwd,
                model=prior["model"] or None,
                effort=prior["effort"] or None,
                resume_session=prior["session_id"] or None,
                cancel_event=cancel_event,
            )
        else:
            latest = load_state(task_ref)
            run_cfg, _src, _drifted = effective_task_run(task_ref.task_dir, latest)
            selection_revision = require_executor_selection(latest, run_cfg)
            if "review" in result_assignment:
                ec = result_assignment["review"]["executor"]
            else:
                ec = resolve_role_executor(run_cfg, role)
            provider = str(ec.get("provider") or "")
            model = str(ec.get("model") or "")
            effort = str(ec.get("effort") or "")
            runner = self.registry.get(provider)
            if runner is None:
                raise RunweldError(
                    "unknown-runner",
                    f"no CLI runner registered for provider {provider!r} (role `{role}`)",
                    f"registered runners: {', '.join(self.registry.list_names())}",
                )
            bin_override = self.binary_overrides.get(runner.name)
            binary = resolve_binary(runner.binary, bin_override)
            if not binary:
                raise RunweldError(
                    "missing-runner-binary",
                    f"CLI binary `{bin_override or runner.binary}` for provider `{runner.name}` (role `{role}`) not found in PATH",
                    "install the CLI or update executors via `runweld profile add|use` or `factory.toml`/`project.toml`",
                )

            add_dirs = [str(task_ref.task_dir)]
            if extra_add_dirs:
                add_dirs.extend(str(d) for d in extra_add_dirs if d)
            if task_ref.project.factory.root.is_dir():
                add_dirs.append(str(task_ref.project.factory.root))
            if not read_only:
                add_dirs.extend(_worktree_git_writable_dirs(tree))
            req = RunRequest(
                prompt=prompt,
                cwd=cwd,
                system_prompt=system_prompt,
                model=model or None,
                effort=effort or None,
                read_only=read_only,
                full_access=not read_only and (full_access is None or bool(full_access)),
                add_dirs=list(dict.fromkeys(add_dirs)),
                binary_override=bin_override,
                cancel_event=cancel_event,
            )
            if runner.capabilities.supports_resume and role != "reviewer":
                record, assignment, repair = session_record(
                    st, req, stage=stage, subkey=subkey, role=role, binary=binary,
                    assignment=result_assignment.get("subkey") if role == "scout" else None,
                )
                req.persist_session = bool(record["scope"] and prompt.strip())
                req.resume_session = prior_session(
                    task_ref, req, record, provider=runner.name, stage=stage, role=role, assignment=assignment,
                    repair=repair, repair_session=resume_session, cycle_id=cycle_id,
                )
                if not req.prompt.strip() or (runner.name == "codex" and not req.persist_session):
                    record = None
            from runweld.engine.slots import reserve_slot

            def reserve() -> dict[str, Any]:
                current = load_state(task_ref)
                if current["status"] != "active" or current["stage"] != latest["stage"]:
                    raise RunweldError("worker-stage-changed", "The workflow stage changed before worker admission")
                current_run, _, _ = effective_task_run(task_ref.task_dir, current)
                if require_executor_selection(current, current_run) != selection_revision:
                    raise RunweldError("executor-selection-raced", "Executor assignments changed while preparing the worker")
                latest_revision = (latest["plan"].get("approved") or {}).get("revision")
                current_revision = (current["plan"].get("approved") or {}).get("revision")
                if current_revision != latest_revision:
                    raise RunweldError("plan-approval-raced", "Plan approval changed while preparing the worker")
                req.env = self._runner_env(
                    task_ref,
                    current,
                    run_cfg=current_run,
                    worktree_override=tree if worktree_override is not None else None,
                )
                return db.insert_attempt(
                    task_ref.pk,
                    stage=stage,
                    subkey=subkey,
                    role=role,
                    provider=runner.name,
                    model=model,
                    effort=effort,
                    status="running",
                    session_id=req.resume_session or "",
                    owner_pid=os.getpid(),
                    assignment=result_assignment,
                )
            attempt = await reserve_slot(
                task_ref, kind="agents", stage=stage, role=role,
                subkey=result_assignment["subkey"] if role == "scout" and "subkey" in result_assignment else subkey,
                permit=lambda: self._dispatch_permit(task_ref), reserve=reserve, cancel=cancel_event,
            )

        from runweld.engine.supervisor import DaemonPaused, defer_unstarted_dispatch, retire_on_prelaunch_error

        with retire_on_prelaunch_error(attempt["id"]):
            logs_dir = task_ref.task_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / f"attempt-{attempt['id']}.log"
            with db.transaction() as conn:
                conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(log_path), attempt["id"]))
            attempt["log_path"] = str(log_path)
            if record is not None:
                save_session_record(task_ref, attempt["id"], record)

            self._emit(
                "attempt.started",
                {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "attempt": attempt},
            )
            from runweld.engine.task_terminal import append_task_timeline
            from runweld.engine.terminal_ui import format_worker_title

            worker_title = format_worker_title(
                role, subkey, str(attempt.get("model") or ""), str(attempt.get("effort") or ""),
            )
            rn = attempt_round_number(attempt, state=st)
            started_ev: dict[str, Any] = {
                "kind": "worker.started",
                "attempt_id": attempt["id"],
                "stage": stage,
                "display_stage": f"round-{rn}" if rn is not None else stage,
                "role": role,
                "subkey": subkey,
                "provider": attempt["provider"],
                "model": attempt.get("model") or "",
                "effort": attempt.get("effort") or "",
                "title": worker_title,
                "msg": f"Running {worker_title}",
            }
            if rn is not None:
                started_ev["round"] = rn
            if review := result_assignment.get("review"):
                started_ev.update(assignment=review["assignment"], range=review["range"], review_scope=review["scope"])
            append_task_timeline(task_ref, started_ev)

            log_handle = log_path.open("a", encoding="utf-8")

            def on_event(ev: RunEvent) -> None:
                line = ""
                if ev.kind == "text":
                    line = ev.text if ev.delta else (ev.text + "\n")
                elif ev.kind == "thinking":
                    line = f"[thinking] {ev.text}\n"
                elif ev.kind == "tool":
                    line = f"▸ {ev.text}\n"
                elif ev.kind == "tool_result":
                    tag = "✓" if ev.ok else "✕"
                    line = f"  {tag} {ev.text}\n" if ev.text else f"  {tag}\n"
                elif ev.kind == "error":
                    line = f"[error] {ev.text}\n"
                elif ev.kind == "status" and ev.text:
                    line = f"{ev.text}\n"
                if line:
                    log_handle.write(line)
                    log_handle.flush()
                self._emit(
                    "attempt.event",
                    {
                        "task_uid": task_ref.full_id,
                        "attempt_id": attempt["id"],
                        "stage": stage,
                        "subkey": subkey,
                        "event": {
                            "kind": ev.kind,
                            "text": ev.text,
                            "tool_id": ev.tool_id,
                            "ok": ev.ok,
                            "delta": ev.delta,
                            "data": ev.data,
                        },
                    },
                )

            def on_spawn(pid: int, pgid: int) -> None:
                db.update_attempt_process(attempt["id"], worker_pid=pid, worker_pgid=pgid)
                db.update_task_lease_worker(task_ref.pk, worker_pid=pid, worker_pgid=pgid)

            req.on_spawn = on_spawn

            try:
                from runweld.engine.worker import run_worker

                res = await run_worker(task_ref, attempt, req, on_event)
                resource_slots.release(attempt["id"])
            except DaemonPaused:
                defer_unstarted_dispatch(attempt["id"])
                self._paused_dispatch.add(task_ref.full_id)
                raise
            finally:
                log_handle.close()
                db.update_task_lease_worker(task_ref.pk, worker_pid=None, worker_pgid=None)

        return attempt, res

    def _set_last_diagnostics(self, task_uid: str, diag: dict[str, Any] | None) -> None:
        store = getattr(self, "_last_diagnostics", None)
        if isinstance(store, dict):
            if diag is None:
                store.pop(task_uid, None)
            else:
                store[task_uid] = diag

    def _finish_agent_attempt(
        self,
        task_ref: TaskRef,
        attempt: dict[str, Any],
        res: RunResult,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        output_head: str | None = None,
        recover_stopped: bool = False,
        recover_failed: bool = False,
        reject_unapplied: bool = False,
    ) -> dict[str, Any]:
        full_summary, summary = summarize_structured_result(
            result,
            raw_text=res.text,
            error=res.error or "",
        )
        finished = db.finish_attempt(
            attempt["id"],
            status=status,
            input_tokens=res.usage.input_tokens,
            output_tokens=res.usage.output_tokens,
            cached_tokens=res.usage.cached_tokens,
            session_id=res.session_id or attempt["session_id"],
            summary=summary,
            error=res.error,
            result_json=result,
            result_head=output_head,
            recover_stopped=recover_stopped,
            recover_failed=recover_failed,
            reject_unapplied=reject_unapplied,
        )
        if finished is None:
            raise recovery_error(attempt, "the reservation disappeared before completion")
        self._emit(
            "attempt.finished",
            {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "attempt": finished},
        )
        from runweld.engine.task_terminal import append_task_timeline

        try:
            fin_st = load_state(task_ref)
        except (RunweldError, OSError, KeyError, ValueError):
            fin_st = None
        fin_stage = str(finished.get("stage") or "")
        fin_rn = attempt_round_number(finished, state=fin_st)
        finished_ev: dict[str, Any] = {
            "kind": "worker.finished",
            "attempt_id": finished["id"],
            "stage": fin_stage,
            "display_stage": f"round-{fin_rn}" if fin_rn is not None else fin_stage,
            "role": finished.get("role") or "",
            "subkey": finished.get("subkey") or "",
            "status": status,
            "summary": full_summary,
            "error": res.error or "",
            "msg": f"{finished.get('subkey') or finished.get('role') or 'worker'} {status}",
        }
        if fin_rn is not None:
            finished_ev["round"] = fin_rn
        append_task_timeline(task_ref, finished_ev)
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": task_ref.task_id})
        return finished

    def _reject_revision(
        self, task_ref: TaskRef, attempt: dict[str, Any], res: RunResult, output_head: str,
        error: RunweldError, validator: StructuredValidator,
    ) -> None:
        try:
            result = validator(self._extract_json_object(res.text), res.text)
        except StructuredValidationError:
            result = {}
        self._finish_agent_attempt(
            task_ref, attempt, replace(res, ok=False, error=error.message), status="failed",
            result={**result, "application_error": error.message}, output_head=output_head,
        )

    def _recover_planner_drafts(
        self, task_ref: TaskRef, st: dict[str, Any], attempts: list[dict[str, Any]],
    ) -> None:
        from runweld.core.structured import validate_prototyper, validate_scout
        from runweld.engine.worker import saved_worker_result

        for item in attempts:
            stage = item["stage"]
            role = item["role"]
            if (
                stage not in ("clarify", "prototype", "spec", "plan")
                or role not in ("planner", "scout", "prototyper")
                or item.get("applied_at")
                or not item["assignment_json"]
            ):
                continue
            meta = attempt_assignment(item)
            schema = meta["schema"]
            if schema not in ("planner_turn", "scout", "prototyper"):
                continue

            if schema == "planner_turn":
                def validator(data: dict[str, Any], raw: str, _s: str = stage) -> dict[str, Any]:
                    return validate_planner_turn(data, stage=_s, raw_text=raw)
            elif schema == "scout":
                def validator(data: dict[str, Any], raw: str) -> dict[str, Any]:
                    return validate_scout(data, raw_text=raw)
            else:
                def validator(data: dict[str, Any], raw: str) -> dict[str, Any]:
                    return validate_prototyper(data, raw_text=raw)

            def _scope_superseded(meta_obj: dict[str, Any], att_item: dict[str, Any]) -> RunweldError | None:
                try:
                    current_scope = assignment_scope(task_ref, st, meta_obj["schema"], meta_obj["subkey"])
                except RunweldError as exc:
                    return exc
                if current_scope != meta_obj["scope"]:
                    return recovery_error(att_item, "the assignment or its approved inputs changed")
                return None

            if item["status"] == "running":
                if db.attempt_process_alive(item):
                    continue
                scope_err = _scope_superseded(meta, item)
                if scope_err is None:
                    # Scope is unchanged (still in same prep stage/inputs): do NOT auto-fail even if HEAD moved,
                    # so normal inspection/revision checks protect unverified branch mutations.
                    continue
                saved = saved_worker_result(task_ref, item, task_worktree_path(task_ref, st))
                if saved:
                    res, head = saved
                    if res.ok and head == meta["before_head"]:
                        self._reject_revision(task_ref, item, res, head, scope_err, validator)
                        continue
                self._finish_agent_attempt(
                    task_ref,
                    item,
                    RunResult(ok=False, error=scope_err.message),
                    status="failed",
                    result={"application_error": scope_err.message},
                    output_head=meta["before_head"],
                )
            elif item["status"] == "done":
                scope_err = _scope_superseded(meta, item)
                if scope_err is None:
                    continue
                try:
                    existing_res = json.loads(item.get("result_json") or "{}")
                except ValueError:
                    existing_res = {}
                if not isinstance(existing_res, dict):
                    existing_res = {}
                self._finish_agent_attempt(
                    task_ref,
                    item,
                    RunResult(ok=False, session_id=item.get("session_id") or "", error=scope_err.message),
                    status="failed",
                    result={**existing_res, "application_error": scope_err.message},
                    output_head=item.get("result_head") or "",
                    reject_unapplied=True,
                )

    async def _try_recover_committed_phase(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        attempt: dict[str, Any],
        *,
        diag: dict[str, Any],
        origin_head: str,
        tree: Path,
        branch: str,
        is_isolated: bool,
        validator: StructuredValidator,
        post_check: PostCheckFn | None,
        configured_checks: list[str] | None,
        cancel_event: asyncio.Event | None,
        run_result: RunResult | None = None,
        allow_retry_failed_checks: bool = False,
    ) -> tuple[dict[str, Any], RunResult, dict[str, Any]]:
        from runweld.engine.recovery import (
            format_recovery_block_detail,
            inspect_attempt_recovery,
            run_phase_recovery_checks,
            synthesize_recovered_phase_payload,
        )
        from runweld.engine.task_terminal import append_task_timeline

        current_head = str(diag["git"]["current_head"])
        assigned_checks = list(diag["phase_checks"]["assigned"])
        missing_checks = list(diag["phase_checks"]["missing"])
        recover_failed = attempt["status"] == "failed"

        env = clean_subprocess_env(
            self._runner_env(task_ref, st, worktree_override=tree if is_isolated else None)
        )
        all_passed = True
        outcomes: dict[str, dict[str, Any]] = {}
        first_failure: dict[str, Any] | None = None
        if missing_checks:
            all_passed, outcomes, first_failure = await run_phase_recovery_checks(
                task_ref,
                attempt,
                tree=tree,
                branch=branch,
                head=current_head,
                missing_checks=missing_checks,
                env=env,
                cancel_event=cancel_event,
            )

        if not all_passed:
            fail_info = first_failure or {}
            failed_cmd = str(fail_info.get("cmd") or "phase check")
            failed_code = fail_info.get("exit_code")
            failed_log = str(fail_info.get("log_path") or "")
            err_msg = (
                f"recovery phase check `{failed_cmd}` failed (exit {failed_code}); "
                f"commits preserved at {current_head[:12]}"
                + (f" (check log: {failed_log})" if failed_log else "")
            )
            failed_res = RunResult(
                ok=False,
                usage=run_result.usage if run_result is not None else RunResult(ok=False).usage,
                session_id=(run_result.session_id if run_result is not None else "") or attempt.get("session_id") or "",
                error=err_msg,
            )
            updated = self._finish_agent_attempt(
                task_ref,
                attempt,
                failed_res,
                status="failed",
                result={"recovery_check_failed": fail_info, "recovery_checks": outcomes},
                output_head=current_head,
                recover_failed=recover_failed,
            )
            refreshed = inspect_attempt_recovery(
                task_ref,
                load_state(task_ref),
                updated,
                tree=tree,
                branch=branch,
                is_isolated=is_isolated,
                configured_checks=configured_checks,
                output_head=current_head,
                error_message=err_msg,
            )
            self._set_last_diagnostics(task_ref.full_id, refreshed)
            raise recovery_error(updated, format_recovery_block_detail(refreshed, base_detail=err_msg))

        # Re-verify strict Branch B invariants after checks complete before recording `done`.
        latest_st = load_state(task_ref)
        final_diag = inspect_attempt_recovery(
            task_ref,
            latest_st,
            attempt,
            tree=tree,
            branch=branch,
            is_isolated=is_isolated,
            configured_checks=configured_checks,
            run_result=run_result,
            output_head=current_head,
            allow_retry_failed_checks=allow_retry_failed_checks,
        )
        if (
            final_diag["branch_decision"] != "recover_committed_work"
            or final_diag["phase_checks"]["missing"]
            or final_diag["git"]["current_head"] != current_head
        ):
            self._set_last_diagnostics(task_ref.full_id, final_diag)
            raise recovery_error(
                attempt,
                format_recovery_block_detail(final_diag, base_detail="worktree changed during recovery checks"),
            )

        commits = list(final_diag["git"]["new_commits"])
        synthesized = synthesize_recovered_phase_payload(tree, commits, assigned_checks)
        try:
            parsed = validator(synthesized, "")
            if post_check is not None:
                post_errors = post_check(parsed, origin_head, current_head)
                if post_errors:
                    raise StructuredValidationError(list(post_errors), raw_text="")
        except StructuredValidationError as exc:
            self._set_last_diagnostics(task_ref.full_id, final_diag)
            raise recovery_error(attempt, f"recovered phase validation failed: {exc}") from exc

        ok_res = RunResult(
            ok=True,
            usage=run_result.usage if run_result is not None else RunResult(ok=True).usage,
            session_id=(run_result.session_id if run_result is not None else "") or attempt.get("session_id") or "",
        )
        saved = self._finish_agent_attempt(
            task_ref,
            attempt,
            ok_res,
            status="done",
            result=parsed,
            output_head=current_head,
            recover_failed=recover_failed,
        )
        self._set_last_diagnostics(task_ref.full_id, None)
        append_task_timeline(
            task_ref,
            {
                "kind": "recovery.committed_work",
                "attempt_id": saved["id"],
                "stage": saved["stage"],
                "subkey": saved["subkey"],
                "head": current_head[:12],
                "commits": [c[:12] for c in commits],
                "checks_run": missing_checks,
                "interrupted_during": diag["last_activity"]["interrupted_during"],
                "msg": (
                    f"Recovered committed work for {saved['subkey']} at {current_head[:12]} "
                    f"after running {len(missing_checks)} missing phase check(s)"
                ),
            },
        )
        return saved, ok_res, parsed

    async def _run_structured_attempt(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        stage: str,
        subkey: str,
        role: str,
        schema_kind: str,
        prompt: str,
        validator: StructuredValidator,
        brief_path: Path | None = None,
        read_only: bool = False,
        full_access: bool | None = None,
        extra_add_dirs: list[str] | None = None,
        cycle_id: int = 1,
        resume_session: str | None = None,
        cancel_event: asyncio.Event | None = None,
        max_repairs: int = 1,
        post_check: PostCheckFn | None = None,
        configured_checks: list[str] | None = None,
        target_head: str | None = None,
        review_target: dict[str, Any] | None = None,
        worktree_override: Path | None = None,
        branch_override: str | None = None,
    ) -> tuple[dict[str, Any], RunResult, dict[str, Any] | None]:
        from runweld.engine.recovery import format_recovery_block_detail, inspect_attempt_recovery
        from runweld.engine.status import (
            acknowledge_failed_attempts,
            acknowledged_failed_attempt_ids,
            acknowledged_legacy_attempt_ids,
            read_run_status_record,
        )
        from runweld.engine.supervisor import is_unstarted_dispatch

        task_tree = task_worktree_path(task_ref, st)
        tree = worktree_override or task_tree
        branch = branch_override or st["branch"]
        is_isolated = (
            (worktree_override is not None and worktree_override.resolve() != task_tree.resolve())
            or (branch_override is not None and branch_override != st["branch"])
        )
        scope = assignment_scope(task_ref, st, schema_kind, subkey)
        task_attempts = db.list_attempts(task_ref.pk)
        status_record = read_run_status_record(task_ref)
        acknowledged = acknowledged_legacy_attempt_ids(status_record)
        acknowledged_failed = acknowledged_failed_attempt_ids(status_record)
        attempts = [
            item for item in task_attempts
            if item["stage"] == stage and item["role"] == role
            and (item["subkey"] == subkey or item["subkey"].startswith(f"{subkey}-repair-"))
            and not is_unstarted_dispatch(item)
            and not (item["id"] in acknowledged and item["status"] == "stopped" and not item["assignment_json"])
            and not (item["id"] in acknowledged_failed and item["status"] == "failed")
            and (role != "scout" or not item["assignment_json"] or attempt_assignment(item)["subkey"] == subkey)
        ]
        matched = {item["id"] for item in attempts}
        for item in task_attempts:
            if item["id"] in matched or item["applied_at"] or not item["assignment_json"]:
                continue
            if item["status"] not in ("done", "running"):
                continue
            meta = attempt_assignment(item)
            if not (schema_kind in ("implementer_phase", "scout") and meta["schema"] == schema_kind):
                raise recovery_error(item, "the pending attempt belongs to a different workflow step")

        if schema_kind != "lander":
            resolved = max((item["id"] for item in attempts if item["applied_at"]), default=0)
            attempts = [item for item in attempts if item["id"] > resolved]
        last = attempts[-1] if attempts else None
        if last and last["status"] == "done":
            parsed = _load_done_attempt_result(
                task_ref,
                last,
                tree=tree,
                branch=branch,
                is_isolated=is_isolated,
                registry=self.registry,
            )
            return last, RunResult(ok=True, session_id=last["session_id"]), parsed

        require_on_branch(tree, branch)
        origin_head = head_sha(tree)
        if target_head is not None and origin_head != target_head:
            raise RunweldError("attempt-target-changed", f"{subkey} was prepared for {target_head[:12]}, HEAD is {origin_head[:12]}")
        clear_up_to = getattr(self, "_clear_failed_up_to", {}).get(task_ref.full_id, 0)
        allow_retry_failed_checks = False
        if (
            last
            and last["status"] == "failed"
            and clear_up_to >= last["id"]
            and all(item["status"] == "failed" for item in attempts)
        ):
            try:
                last_rejected = json.loads(last["result_json"] or "{}") if last.get("result_json") else {}
            except ValueError:
                last_rejected = {}
            last_errors = last_rejected.get("repair_errors") if isinstance(last_rejected, dict) else None
            final_subkey = subkey if max_repairs == 0 else f"{subkey}-repair-{max_repairs}"
            exhausted = (not last_errors) or (last["subkey"] == final_subkey)
            if exhausted:
                metas = [attempt_assignment(item) for item in attempts]
                dirty = dirty_paths(tree)
                if all(m.get("before_head") == origin_head for m in metas) and not dirty:
                    acknowledge_failed_attempts(task_ref, [item["id"] for item in attempts], state=st)
                    attempts = []
                    last = None
                elif schema_kind == "implementer_phase" and not dirty and not last_errors:
                    clear_diag = inspect_attempt_recovery(
                        task_ref,
                        st,
                        last,
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        configured_checks=configured_checks,
                        allow_retry_failed_checks=True,
                    )
                    if clear_diag["branch_decision"] == "recover_committed_work":
                        allow_retry_failed_checks = True
                    else:
                        self._set_last_diagnostics(task_ref.full_id, clear_diag)
                        detail = format_recovery_block_detail(
                            clear_diag,
                            base_detail=f"branch HEAD moved since failed attempt #{last['id']}; inspect before retrying",
                        )
                        raise recovery_error(last, detail)
                else:
                    detail = (
                        f"worktree has uncommitted changes ({', '.join(dirty[:5])}); clean or inspect before retrying"
                        if dirty
                        else f"branch HEAD moved since failed attempt #{last['id']}; inspect before retrying"
                    )
                    diag = inspect_attempt_recovery(
                        task_ref,
                        st,
                        last,
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        configured_checks=configured_checks,
                        error_message=detail,
                    )
                    self._set_last_diagnostics(task_ref.full_id, diag)
                    raise recovery_error(last, detail)
        if last and last["status"] == "stopped" and last["result_head"] == origin_head:
            meta = attempt_assignment(last)
            if schema_kind == "reviewer":
                check_result_revision(task_ref, last, origin_head, registry=self.registry)
            if meta["before_head"] == origin_head and not dirty_paths(tree):
                attempts = []
                last = None
        if last and db.can_recover_stopped_result(last):
            from runweld.engine.worker import saved_worker_result

            saved = saved_worker_result(task_ref, last, tree)
            if saved and saved[0].stopped and saved[1] == attempt_assignment(last)["before_head"] == origin_head:
                if not dirty_paths(tree):
                    attempts = []
                    last = None

        current_prompt = prompt
        resume_sid = resume_session
        repair_of = None
        for turn in range(max_repairs + 1):
            current_subkey = subkey if not turn else f"{subkey}-repair-{turn}"
            prior = next((item for item in reversed(attempts) if item["subkey"] == current_subkey), None)
            if prior:
                meta = attempt_assignment(prior)
                if meta["scope"] != scope or meta["schema"] != schema_kind:
                    raise recovery_error(prior, "the assignment or its approved inputs changed")
                if is_isolated and (
                    meta.get("worktree") != str(tree.resolve()) or meta.get("branch") != branch
                ):
                    raise recovery_error(prior, "the phase worktree or branch changed")
                if schema_kind == "reviewer":
                    check_result_revision(task_ref, prior, origin_head, registry=self.registry)
                origin_head = meta["before_head"]
            if prior and prior["status"] == "failed":
                rejected = json.loads(prior["result_json"] or "{}")
                errors = rejected.get("repair_errors")
                if not errors or turn == max_repairs:
                    diag = inspect_attempt_recovery(
                        task_ref,
                        st,
                        prior,
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        configured_checks=configured_checks,
                        error_message=prior["error"] or "",
                        allow_retry_failed_checks=allow_retry_failed_checks,
                    )
                    if not errors and schema_kind == "implementer_phase" and diag["branch_decision"] == "recover_committed_work":
                        return await self._try_recover_committed_phase(
                            task_ref,
                            st,
                            prior,
                            diag=diag,
                            origin_head=origin_head,
                            tree=tree,
                            branch=branch,
                            is_isolated=is_isolated,
                            validator=validator,
                            post_check=post_check,
                            configured_checks=configured_checks,
                            cancel_event=cancel_event,
                            allow_retry_failed_checks=allow_retry_failed_checks,
                        )
                    self._set_last_diagnostics(task_ref.full_id, diag)
                    base_detail = prior["error"] or "the worker left no validated result"
                    raise recovery_error(prior, format_recovery_block_detail(diag, base_detail=base_detail))
                if prior is last:
                    _check_attempt_revision(
                        task_ref,
                        prior,
                        prior["result_head"],
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        registry=self.registry,
                    )
                attempt = prior
                res = RunResult(ok=True, session_id=prior["session_id"], text=rejected["text"])
            else:
                recover_stopped = prior is not None and db.can_recover_stopped_result(prior)
                if prior and prior["status"] != "running" and not recover_stopped:
                    diag = inspect_attempt_recovery(
                        task_ref,
                        st,
                        prior,
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        configured_checks=configured_checks,
                    )
                    self._set_last_diagnostics(task_ref.full_id, diag)
                    raise recovery_error(
                        prior,
                        format_recovery_block_detail(
                            diag,
                            base_detail=f"the {prior['status']} worker left no validated result",
                        ),
                    )
                if prior:
                    try:
                        from runweld.engine.worker import worker_result_path
                    except ModuleNotFoundError as exc:
                        if exc.name != "runweld.engine.worker":
                            raise
                        raise recovery_error(prior, "the previous worker cannot be reattached") from exc
                    output_path = worker_result_path(task_ref, prior["id"])
                    if recover_stopped and not output_path.is_file():
                        diag = inspect_attempt_recovery(
                            task_ref,
                            st,
                            prior,
                            tree=tree,
                            branch=branch,
                            is_isolated=is_isolated,
                            configured_checks=configured_checks,
                        )
                        self._set_last_diagnostics(task_ref.full_id, diag)
                        raise recovery_error(
                            prior,
                            format_recovery_block_detail(
                                diag,
                                base_detail="the stopped worker left no saved result",
                            ),
                        )
                    if not output_path.parent.is_dir():
                        if schema_kind == "implementer_phase" and not recover_stopped:
                            diag = inspect_attempt_recovery(
                                task_ref,
                                st,
                                prior,
                                tree=tree,
                                branch=branch,
                                is_isolated=is_isolated,
                                configured_checks=configured_checks,
                            )
                            if diag["branch_decision"] == "recover_committed_work":
                                return await self._try_recover_committed_phase(
                                    task_ref,
                                    st,
                                    prior,
                                    diag=diag,
                                    origin_head=origin_head,
                                    tree=tree,
                                    branch=branch,
                                    is_isolated=is_isolated,
                                    validator=validator,
                                    post_check=post_check,
                                    configured_checks=configured_checks,
                                    cancel_event=cancel_event,
                                )
                            self._set_last_diagnostics(task_ref.full_id, diag)
                        raise recovery_error(prior, "the previous launch has no worker reservation")
                elif review_target is not None and brief_path is not None:
                    atomic_write_text(brief_path, prompt)
                try:
                    attempt, res = await self._run_agent_attempt(
                        task_ref,
                        st,
                        stage=stage,
                        subkey=current_subkey,
                        role=role,
                        prompt=current_prompt,
                        read_only=read_only,
                        full_access=full_access,
                        extra_add_dirs=extra_add_dirs,
                        cycle_id=cycle_id,
                        resume_session=resume_sid,
                        cancel_event=cancel_event,
                        result_assignment={
                            "version": 11,
                            "schema": schema_kind,
                            "scope": scope,
                            "subkey": subkey,
                            "before_head": origin_head,
                            **({"worktree": str(tree.resolve()), "branch": branch} if is_isolated else {}),
                            **({"review": review_target} if review_target is not None else {}),
                            **({"repair_of": repair_of} if repair_of is not None else {}),
                        },
                        prior=prior,
                        worktree_override=tree if is_isolated else None,
                    )
                except RunweldError as exc:
                    if exc.code in ("worker-uncertain", "worker-stalled", "worker-inactive", "worker-check-running"):
                        latest_att = prior or next(
                            (
                                item for item in reversed(db.list_attempts(task_ref.pk))
                                if item["stage"] == stage and item["role"] == role and item["subkey"] == current_subkey
                            ),
                            None,
                        )
                        if latest_att is not None and latest_att.get("assignment_json"):
                            diag = inspect_attempt_recovery(
                                task_ref,
                                st,
                                latest_att,
                                tree=tree,
                                branch=branch,
                                is_isolated=is_isolated,
                                configured_checks=configured_checks,
                                error_code=exc.code,
                                error_message=exc.message,
                            )
                            if (
                                schema_kind == "implementer_phase"
                                and not recover_stopped
                                and diag["branch_decision"] == "recover_committed_work"
                            ):
                                return await self._try_recover_committed_phase(
                                    task_ref,
                                    st,
                                    latest_att,
                                    diag=diag,
                                    origin_head=origin_head,
                                    tree=tree,
                                    branch=branch,
                                    is_isolated=is_isolated,
                                    validator=validator,
                                    post_check=post_check,
                                    configured_checks=configured_checks,
                                    cancel_event=cancel_event,
                                )
                            self._set_last_diagnostics(task_ref.full_id, diag)
                            raise RunweldError(
                                exc.code,
                                format_recovery_block_detail(diag, base_detail=exc.message),
                                exc.fix,
                            ) from exc
                    raise
                if recover_stopped:
                    if cancel_event is not None and cancel_event.is_set():
                        return attempt, RunResult(ok=False, stopped=True), None
                    if not res.ok or res.stopped:
                        raise recovery_error(attempt, res.error or "the stopped worker left no successful result")
                output_head = ""
                try:
                    from runweld.engine.worker import worker_result_path
                except ModuleNotFoundError as exc:
                    if exc.name != "runweld.engine.worker":
                        raise
                    output_head = head_sha(tree)
                else:
                    output_path = worker_result_path(task_ref, attempt["id"])
                    if output_path.is_file():
                        try:
                            raw = json.loads(read_task_text(output_path, direct=True))
                            output_head = str(raw.get("output_head") or "") if isinstance(raw, dict) else ""
                        except (OSError, ValueError) as exc:
                            raise recovery_error(attempt, "could not read the saved worker result revision") from exc
                if res.stopped:
                    stopped = self._finish_agent_attempt(
                        task_ref, attempt, res, status="stopped", output_head=output_head or origin_head,
                    )
                    return stopped, res, None
                if not res.ok:
                    diag = inspect_attempt_recovery(
                        task_ref,
                        st,
                        attempt,
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        configured_checks=configured_checks,
                        run_result=res,
                        output_head=output_head,
                        error_message=res.error or "",
                    )
                    if schema_kind == "implementer_phase" and diag["branch_decision"] == "recover_committed_work":
                        return await self._try_recover_committed_phase(
                            task_ref,
                            st,
                            attempt,
                            diag=diag,
                            origin_head=origin_head,
                            tree=tree,
                            branch=branch,
                            is_isolated=is_isolated,
                            validator=validator,
                            post_check=post_check,
                            configured_checks=configured_checks,
                            cancel_event=cancel_event,
                            run_result=res,
                        )
                    self._set_last_diagnostics(task_ref.full_id, diag)
                    failed = self._finish_agent_attempt(task_ref, attempt, res, status="failed", output_head=output_head)
                    return failed, res, None

                try:
                    _check_attempt_revision(
                        task_ref,
                        attempt,
                        output_head,
                        tree=tree,
                        branch=branch,
                        is_isolated=is_isolated,
                        registry=self.registry,
                    )
                except RunweldError as exc:
                    if not recover_stopped:
                        self._reject_revision(task_ref, attempt, res, output_head, exc, validator)
                    raise
                try:
                    raw_obj = self._extract_json_object(res.text)
                    parsed = validator(raw_obj, res.text)
                    if parsed.get("commits"):
                        try:
                            commits = [resolve_commit(tree, ref) for ref in parsed["commits"]]
                        except RunweldError as exc:
                            raise StructuredValidationError([exc.message], raw_text=res.text) from exc
                        if any(not is_ancestor(tree, commit, output_head) for commit in commits):
                            raise StructuredValidationError(["reported commits must be on the worker's resulting revision"], raw_text=res.text)
                        parsed["commits"] = commits
                    if post_check is not None:
                        post_errors = post_check(parsed, origin_head, output_head)
                        if post_errors:
                            raise StructuredValidationError(list(post_errors), raw_text=res.text)
                except StructuredValidationError as exc:
                    errors = exc.errors
                    err_msg = f"{schema_kind} validation failed: {exc}"
                    if recover_stopped:
                        raise recovery_error(attempt, err_msg) from exc
                    failed_res = RunResult(ok=False, text=res.text, usage=res.usage, session_id=res.session_id, error=err_msg)
                    attempt = self._finish_agent_attempt(
                        task_ref, attempt, failed_res, status="failed",
                        result={"repair_errors": errors, "text": res.text}, output_head=output_head,
                    )
                    if turn == max_repairs:
                        self._last_errors[task_ref.full_id] = err_msg
                        return attempt, failed_res, None
                else:
                    if schema_kind == "planner_turn" and stage in ("clarify", "prototype", "spec", "plan"):
                        arts = planner_artifacts(task_ref, stage, parsed.get("action", ""))
                        if stage in ("spec", "plan") or any(
                            arts.get(k) is not None for k in ("spec.md", "plan.md", "summary.md")
                        ):
                            parsed["_draft_artifacts"] = arts
                    saved = self._finish_agent_attempt(
                        task_ref, attempt, res, status="done", result=parsed,
                        output_head=output_head, recover_stopped=recover_stopped,
                    )
                    return saved, res, parsed

            repair_of = attempt["id"]
            self._emit(
                "attempt.repairing",
                {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "stage": stage,
                 "subkey": subkey, "attempt_id": attempt["id"], "errors": errors},
            )
            repair = format_repair_prompt(schema_kind, errors, previous_output=res.text)
            runner = self.registry.get(str(attempt.get("provider") or ""))
            if schema_kind == "reviewer":
                check_result_revision(task_ref, attempt, origin_head, registry=self.registry)
                resume_sid = None
                current_prompt = f"{prompt.rstrip()}\n\n{repair}"
            elif runner and runner.capabilities.supports_resume and res.session_id:
                resume_sid = res.session_id
                current_prompt = repair
            else:
                resume_sid = None
                brief_note = f"Original brief: `{brief_path}`\n\n" if brief_path else ""
                current_prompt = f"{brief_note}{repair}"

        raise AssertionError("structured attempt exhausted its repair budget")

    def _record_blocker(
        self,
        task_ref: TaskRef,
        *,
        stage: str,
        subkey: str,
        parsed: dict[str, Any],
        phase: int | None = None,
        attempt_id: int | None = None,
    ) -> dict[str, Any]:
        blocker = {
            "stage": stage,
            "phase": phase,
            "subkey": subkey,
            "reason": parsed.get("reason") or "question",
            "question": parsed.get("question") or "",
            "paths": list(parsed.get("paths") or []),
            "partial_became": parsed.get("partial_became"),
            "at": utc_now(),
        }
        if "verdict_index" in parsed:
            blocker["verdict_index"] = parsed["verdict_index"]
        if "divergence" in parsed:
            blocker["divergence"] = parsed["divergence"]
        for extra_key in ("checks", "cases", "requirements", "evidence", "next_step", "head", "classifications", "items"):
            if extra_key in parsed and parsed[extra_key] is not None:
                blocker[extra_key] = parsed[extra_key]

        def record() -> None:
            with mutate_state(task_ref) as mst:
                if "verdict_index" in blocker:
                    require_round_limit_verdict(mst, blocker, head_sha(task_worktree_path(task_ref, mst)))
                mst["build_blocker"] = blocker
                record_history(mst, f"{stage}.blocked", f"{subkey}: {blocker['reason']} — {blocker['question'][:120]}")

        if attempt_id is None:
            record()
        else:
            apply_result(task_ref, {"id": attempt_id, "subkey": subkey}, [], mutate=record)
        self._emit(
            "task.blocked",
            {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "blocker": blocker},
        )
        from runweld.engine.task_terminal import append_task_timeline

        append_task_timeline(
            task_ref,
            {
                "kind": "task.blocked",
                "stage": stage,
                "subkey": subkey,
                "reason": blocker["reason"],
                "msg": str(blocker["question"] or blocker["reason"]),
                "osc_kind": "question",
            },
        )
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": task_ref.task_id})
        return blocker

    def _resolve_blocker_before_run(
        self,
        task_ref: TaskRef,
        *,
        grant_round: bool = False,
        clear_blocker: bool = False,
    ) -> dict[str, Any] | None:
        """Guard human-gated blockers so automatic recovery or plain re-runs never bypass limits.

        Returns the active blocker dict if execution must remain paused for the human, or None if clear.
        """
        st = load_state(task_ref)
        cur = st.get("build_blocker")
        if not isinstance(cur, dict) or not cur:
            return None
        reason = str(cur.get("reason") or "question")
        if reason == "max_auto_rounds":
            pq = st["judge"].get("pending_question")
            if not grant_round or (pq and not pq.get("answer")):
                return cur
            start_feedback_round(task_ref, grant=cur)
            return None
        if reason == "branch_diverged" and not clear_blocker:
            tree = task_worktree_path(task_ref, st)
            fin_cfg = (st.get("run") or {}).get("finish") or {}
            fin_how = str(fin_cfg.get("how") or "ff-only")
            fin_target = str(fin_cfg.get("target") or "main")
            try:
                div = check_branch_divergence(
                    task_ref.project.checkout,
                    tree,
                    base=str(st.get("base") or ""),
                    branch=str(st.get("branch") or ""),
                    target=fin_target,
                    how=fin_how,
                )
            except (RunweldError, OSError):
                return cur
            if not div["blocks"]:
                with mutate_state(task_ref) as mst:
                    mst["build_blocker"] = None
                    record_history(mst, "build.unblocked", f"branch synced with `{fin_target}`")
                return None
            return cur
        if reason == "check_integrity":
            from runweld.workflow.review import inspect_check_integrity

            tree = task_worktree_path(task_ref, st)
            try:
                integrity = inspect_check_integrity(st, task_ref.task_dir, tree)
            except (RunweldError, OSError):
                return cur
            if not integrity["blocking"]:
                with mutate_state(task_ref) as mst:
                    mst["build_blocker"] = None
                    record_history(mst, "build.unblocked", "check/baseline integrity resolved")
                return None
            return cur
        if clear_blocker:
            with mutate_state(task_ref) as mst:
                now = utc_now()
                cur_bl = mst.get("build_blocker")
                if isinstance(cur_bl, dict) and cur_bl.get("stage") == "review":
                    cycles = (mst.get("review") or {}).get("cycles") or []
                    if cycles:
                        cycle = cycles[-1]
                        bl_head = cur_bl.get("head")
                        if cur_bl.get("reason") in REVIEW_CHECK_BLOCKER_REASONS:
                            blocked_cmds = set(cur_bl.get("checks") or [])
                            for rec in cycle.get("checks") or []:
                                if (
                                    not rec.get("cleared_at")
                                    and rec.get("exit_code", 0) != 0
                                    and (not bl_head or rec.get("head") == bl_head)
                                    and (not blocked_cmds or rec.get("cmd") in blocked_cmds)
                                ):
                                    rec["cleared_at"] = now
                        elif cur_bl.get("reason") == "requirement_unavailable":
                            blocked_cases = set(cur_bl.get("cases") or [])
                            for rec in cycle.get("results") or []:
                                if (
                                    not rec.get("cleared_at")
                                    and rec.get("outcome") == "not-reached"
                                    and (not bl_head or rec.get("head") == bl_head)
                                    and (not blocked_cases or rec.get("case") in blocked_cases)
                                ):
                                    rec["cleared_at"] = now
                mst["build_blocker"] = None
                record_history(mst, "build.unblocked", "blocker cleared by human")
            return None
        return cur

    def _guard_branch_divergence(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        stage: str,
        subkey: str,
        tree: Path,
    ) -> bool:
        return guard_branch_divergence(self, task_ref, st, stage=stage, subkey=subkey, tree=tree)

    def _read_redacted_check_log(self, task_ref: TaskRef, log_path: Path, *, max_bytes: int = 256 * 1024) -> str:
        if not log_path.is_file():
            return ""
        try:
            raw = read_direct_bytes_bounded(log_path, max_bytes=max_bytes)
        except (OSError, ValueError):
            try:
                with log_path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - max_bytes))
                    raw = fh.read(max_bytes)
            except OSError:
                return ""
        return redact_secret_text(task_ref.project, raw.decode("utf-8", errors="replace"))

    async def run_review_check(
        self,
        task_ref: TaskRef,
        *,
        cmd: str,
        role: str = "engine",
        cycle_id: int | None = None,
        head: str | None = None,
        params: str | dict[str, Any] | None = None,
        fixture: str | None = None,
        force: bool = False,
        reason: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Run or reuse a review check for `role`, coalescing identical in-flight checks.

        Reuses a verified passing receipt when `cmd`, exact `HEAD`, clean worktree fingerprint,
        runtime/environment digest, and optional `params`/`fixture` match — unless `force=True`
        or an explicit `reason` is provided.
        """
        st = load_state(task_ref)
        cycles = (st.get("review") or {}).get("cycles") or []
        if not cycles:
            raise RunweldError("no-cycle", "review has not been started yet", f"run `runweld review start {st['id']}`")
        resolved_cycle_id = int(cycles[-1]["id"]) if cycle_id is None else int(cycle_id)
        tree = task_worktree_path(task_ref, st)
        cur_head = head_sha(tree) if head is None else head
        cancel = cancel_event if cancel_event is not None else asyncio.Event()
        return await self._run_shell_check(
            task_ref,
            st,
            cycle_id=resolved_cycle_id,
            cmd_str=cmd,
            cur_head=cur_head,
            cancel_event=cancel,
            role=role,
            params=params,
            fixture=fixture,
            force=force,
            rerun_reason=reason,
        )

    async def _await_inflight_check(
        self,
        future: asyncio.Future[dict[str, Any]],
        cancel_event: asyncio.Event,
    ) -> dict[str, Any]:
        if future.done():
            return future.result()
        cancel_task = asyncio.create_task(cancel_event.wait())
        shielded = asyncio.shield(future)
        try:
            done, _pending = await asyncio.wait(
                {shielded, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done and not shielded.done():
                shielded.cancel()
                raise asyncio.CancelledError
            return shielded.result()
        finally:
            if not cancel_task.done():
                cancel_task.cancel()

    async def _run_shell_check(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        cycle_id: int,
        cmd_str: str,
        cur_head: str,
        cancel_event: asyncio.Event,
        transient_retry: int = 0,
        role: str = "engine",
        params: str | dict[str, Any] | None = None,
        fixture: str | None = None,
        force: bool = False,
        rerun_reason: str | None = None,
    ) -> dict[str, Any]:
        from runweld.engine.supervisor import (
            LOST_CHECK, DaemonPaused, apply_shell_check, is_unstarted_dispatch, require_shell_check_head, run_shell_check,
            shell_check_result,
        )
        from runweld.engine.task_terminal import append_task_timeline

        if cancel_event.is_set():
            raise asyncio.CancelledError
        tree = task_worktree_path(task_ref, st)
        required = cmd_str in (st["run"]["checks"].get("required") or [])
        require_shell_check_head(tree, cur_head, required=required)

        norm_role = str(role or "engine").strip() or "engine"
        norm_rerun_reason = rerun_reason.strip() if isinstance(rerun_reason, str) and rerun_reason.strip() else None
        effective_env = clean_subprocess_env(self._runner_env(task_ref, st))
        eq_ctx = build_check_equivalence_context(
            task_ref,
            st,
            tree,
            cmd=cmd_str,
            head=cur_head,
            env=effective_env,
            params=params,
            fixture=fixture,
        )
        eq_key = eq_ctx["equivalence_key"]
        env_digest = eq_ctx["env_digest"]
        is_clean = bool(eq_ctx["clean"])
        allow_reuse = (not force) and (norm_rerun_reason is None) and transient_retry == 0 and is_clean

        if allow_reuse:
            reused = record_check_reuse(
                task_ref,
                cmd=cmd_str,
                role=norm_role,
                head=cur_head,
                cycle_id=cycle_id,
                env=effective_env,
                params=params,
                fixture=fixture,
                eq_ctx=eq_ctx,
            )
            if reused is not None:
                append_task_timeline(
                    task_ref,
                    {
                        "kind": "check.reused",
                        "cmd": cmd_str,
                        "head": cur_head[:12],
                        "role": norm_role,
                        "reused_from_attempt": reused.get("reused_from_attempt"),
                        "msg": f"Check reused ({norm_role}): {cmd_str}",
                    },
                )
                return {
                    "kind": "check",
                    "cmd": cmd_str,
                    "exit": 0,
                    "classification": None,
                    "retry_count": 0,
                    "reused": True,
                    "coalesced": False,
                    "reused_from_attempt": reused.get("reused_from_attempt"),
                    "reused_by": list(reused.get("source_reused_by") or reused.get("reused_by") or [norm_role]),
                    "attempt_id": None,
                    "equivalence_key": eq_key,
                    "env_digest": env_digest,
                    "clean": True,
                    "log": reused.get("log"),
                    "role": norm_role,
                }

        inflight_map: dict[tuple[str, str, str], asyncio.Future[dict[str, Any]]] | None = getattr(
            self, "_inflight_checks", None,
        )
        if inflight_map is None:
            inflight_map = {}
            self._inflight_checks = inflight_map
        inflight_key = (task_ref.full_id, cur_head, eq_key)
        leader_fut: asyncio.Future[dict[str, Any]] | None = None

        if allow_reuse:
            existing_fut = inflight_map.get(inflight_key)
            if existing_fut is not None and not existing_fut.done():
                try:
                    leader_res = await self._await_inflight_check(existing_fut, cancel_event)
                except asyncio.CancelledError:
                    if cancel_event.is_set():
                        raise
                    leader_res = None
                if leader_res is not None:
                    if leader_res.get("exit") == 0 and leader_res.get("clean") is True:
                        if head_sha(tree) == cur_head and not dirty_paths(tree):
                            reused = record_check_reuse(
                                task_ref,
                                cmd=cmd_str,
                                role=norm_role,
                                head=cur_head,
                                cycle_id=cycle_id,
                                env=effective_env,
                                params=params,
                                fixture=fixture,
                                eq_ctx=eq_ctx,
                            )
                            if reused is not None:
                                append_task_timeline(
                                    task_ref,
                                    {
                                        "kind": "check.reused",
                                        "cmd": cmd_str,
                                        "head": cur_head[:12],
                                        "role": norm_role,
                                        "coalesced": True,
                                        "reused_from_attempt": reused.get("reused_from_attempt"),
                                        "msg": f"Check coalesced & reused ({norm_role}): {cmd_str}",
                                    },
                                )
                                return {
                                    "kind": "check",
                                    "cmd": cmd_str,
                                    "exit": 0,
                                    "classification": None,
                                    "retry_count": 0,
                                    "reused": True,
                                    "coalesced": True,
                                    "reused_from_attempt": reused.get("reused_from_attempt"),
                                    "reused_by": list(
                                        reused.get("source_reused_by") or reused.get("reused_by") or [norm_role]
                                    ),
                                    "attempt_id": None,
                                    "equivalence_key": eq_key,
                                    "env_digest": env_digest,
                                    "clean": True,
                                    "log": reused.get("log"),
                                    "role": norm_role,
                                }
                    else:
                        return {
                            "kind": "check",
                            "cmd": cmd_str,
                            "exit": int(leader_res.get("exit", 1)),
                            "classification": leader_res.get("classification"),
                            "retry_count": int(leader_res.get("retry_count", 0)),
                            "reused": False,
                            "coalesced": True,
                            "reused_from_attempt": None,
                            "reused_by": [],
                            "attempt_id": leader_res.get("attempt_id"),
                            "equivalence_key": eq_key,
                            "env_digest": env_digest,
                            "clean": bool(leader_res.get("clean")),
                            "log": leader_res.get("log"),
                            "role": norm_role,
                        }
            leader_fut = asyncio.get_running_loop().create_future()
            leader_fut.add_done_callback(lambda f: None if f.cancelled() else f.exception())
            inflight_map[inflight_key] = leader_fut

        try:
            digest_basis = f"{cur_head}\0{cmd_str}"
            if eq_ctx.get("fixture") or eq_ctx.get("params") is not None:
                digest_basis += "\0" + json.dumps(
                    {"fixture": eq_ctx.get("fixture"), "params": eq_ctx.get("params")},
                    sort_keys=True,
                    ensure_ascii=False,
                )
            digest = sha256_text(digest_basis)
            cycles = (st.get("review") or {}).get("cycles") or []
            cur_cycle = next((c for c in reversed(cycles) if c.get("id") == cycle_id), None)
            rerun_n = sum(
                1
                for rec in ((cur_cycle or {}).get("checks") or [])
                if rec.get("head") == cur_head and rec.get("cmd") == cmd_str and rec.get("cleared_at")
            )
            base_assignment = f"check-v11-{cycle_id}-{digest[:16]}" + (f"-r{rerun_n}" if rerun_n else "")
            assignment = f"{base_assignment}-transient-{transient_retry}" if transient_retry else base_assignment
            all_shell = [a for a in db.list_attempts(task_ref.pk) if a["provider"] == "shell"]
            attempt: dict[str, Any] | None = None
            lost = 0

            # Cross-process coalescing: adopt an already running shell attempt with identical equivalence key.
            if allow_reuse:
                running_match = [
                    a
                    for a in all_shell
                    if a["status"] == "running"
                    and not is_unstarted_dispatch(a)
                    and a["subkey"] == assignment
                ]
                if running_match:
                    attempt = running_match[-1]

            if attempt is None:
                attempts = [a for a in all_shell if a["subkey"] == assignment]
                attempt = attempts[-1] if attempts else None
                lost = sum(a["status"] == "stopped" and a["error"] == LOST_CHECK for a in attempts)
                if attempt is not None and attempt["error"] == LOST_CHECK and lost > 1:
                    raise RunweldError("check-outcome-unknown", f"Check #{attempt['id']} was lost after one retry")
                if attempt is not None and (
                    is_unstarted_dispatch(attempt)
                    or (attempt["status"] == "stopped" and attempt["error"] in (LOST_CHECK, "stopped by user"))
                ):
                    attempt = None
                if attempt is not None and attempt["status"] in ("done", "failed"):
                    needs_fresh = (
                        force
                        or norm_rerun_reason is not None
                        or bool(attempt.get("applied_at"))
                    )
                    if needs_fresh:
                        prior_count = sum(
                            1 for a in all_shell if str(a["subkey"]).startswith(base_assignment)
                        )
                        fresh_base = f"{base_assignment}-run-{prior_count + 1}"
                        assignment = (
                            f"{fresh_base}-transient-{transient_retry}" if transient_retry else fresh_base
                        )
                        attempt = None
                    else:
                        result = shell_check_result(attempt, cmd=cmd_str, head=cur_head)
                        if result.get("invalidated") is True or (
                            required and type(result.get("exit_code")) is int and result.get("clean") is not True
                        ):
                            attempt = None

            new_attempt = attempt is None
            if attempt is None:
                from runweld.engine.slots import reserve_slot

                def reserve() -> dict[str, Any]:
                    current = load_state(task_ref)
                    if current["status"] != "active" or current["stage"] != st["stage"]:
                        raise RunweldError("check-stage-changed", "The workflow stage changed before check admission")
                    return db.insert_attempt(
                        task_ref.pk, stage="review", subkey=assignment, role="checks", provider="shell",
                        model=cmd_str[:80], status="running", owner_pid=os.getpid(),
                    )
                attempt = await reserve_slot(
                    task_ref, kind="checks", stage="review", role="checks", subkey=assignment,
                    permit=lambda: self._dispatch_permit(task_ref), reserve=reserve, cancel=cancel_event,
                )
            logs_dir = task_ref.task_dir / "logs"
            logs_dir.mkdir(exist_ok=True)
            log_path = logs_dir / f"attempt-{attempt['id']}.log"
            if new_attempt:
                with db.transaction() as conn:
                    conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(log_path), attempt["id"]))
                attempt["log_path"] = str(log_path)
                self._emit("attempt.started", {"task_uid": task_ref.full_id, "attempt": attempt})

            try:
                finished = await run_shell_check(
                    task_ref, attempt, cwd=tree, env=effective_env,
                    log_path=log_path, cmd=cmd_str, head=cur_head, launch=new_attempt, cancel=cancel_event,
                    supervised=self.owner_kind == "supervisor",
                )
            except DaemonPaused:
                self._paused_dispatch.add(task_ref.full_id)
                raise
            except RunweldError as exc:
                if exc.code != "check-lost" or lost:
                    raise
                if leader_fut is not None and inflight_map.get(inflight_key) is leader_fut:
                    inflight_map.pop(inflight_key, None)
                retried = await self._run_shell_check(
                    task_ref, st, cycle_id=cycle_id, cmd_str=cmd_str, cur_head=cur_head,
                    cancel_event=cancel_event, transient_retry=transient_retry,
                    role=norm_role, params=params, fixture=fixture, force=force, rerun_reason=norm_rerun_reason,
                )
                if leader_fut is not None and not leader_fut.done():
                    leader_fut.set_result(retried)
                return retried

            res_meta = shell_check_result(finished, cmd=cmd_str, head=cur_head)
            code = int(res_meta["exit_code"])
            actual_clean = res_meta.get("clean") is True
            self._emit("attempt.finished", {"task_uid": task_ref.full_id, "attempt": finished})

            cls_meta: dict[str, Any] | None = None
            if code != 0 and not cancel_event.is_set():
                redacted_out = self._read_redacted_check_log(task_ref, log_path)
                cls_meta = classify_check_failure(
                    cmd=cmd_str,
                    exit_code=code,
                    output=redacted_out,
                    log_path=str(log_path),
                    baseline=(st.get("plan") or {}).get("baseline"),
                )
                if cls_meta["classification"] == "transient_error" and transient_retry == 0:
                    with db.transaction() as conn:
                        conn.execute(
                            "UPDATE task_attempts SET applied_at = ? WHERE id = ? AND applied_at IS NULL",
                            (utc_now(), finished["id"]),
                        )
                    append_task_timeline(
                        task_ref,
                        {
                            "kind": "check.retrying",
                            "attempt_id": finished["id"],
                            "cmd": cmd_str,
                            "head": cur_head[:12],
                            "classification": "transient_error",
                            "reason": cls_meta["reason"],
                            "msg": f"Transient check error ({cls_meta['reason']}); retrying once: {cmd_str}",
                        },
                    )
                    if leader_fut is not None and inflight_map.get(inflight_key) is leader_fut:
                        inflight_map.pop(inflight_key, None)
                    retried = await self._run_shell_check(
                        task_ref,
                        st,
                        cycle_id=cycle_id,
                        cmd_str=cmd_str,
                        cur_head=cur_head,
                        cancel_event=cancel_event,
                        transient_retry=1,
                        role=norm_role,
                        params=params,
                        fixture=fixture,
                        force=force,
                        rerun_reason=norm_rerun_reason,
                    )
                    if leader_fut is not None and not leader_fut.done():
                        leader_fut.set_result(retried)
                    return retried

            if not cancel_event.is_set():
                apply_shell_check(
                    task_ref, finished, cwd=tree, cycle_id=cycle_id, cmd=cmd_str, head=cur_head,
                    log_path=log_path, retry_count=transient_retry,
                    equivalence_key=eq_key, env_digest=env_digest, role=norm_role,
                    params=eq_ctx.get("params"), fixture=eq_ctx.get("fixture"),
                    rerun_reason=norm_rerun_reason, force=force,
                )
            outcome = {
                "kind": "check",
                "cmd": cmd_str,
                "exit": code,
                "classification": cls_meta["classification"] if cls_meta is not None else None,
                "retry_count": transient_retry,
                "reused": False,
                "coalesced": False,
                "reused_from_attempt": None,
                "reused_by": [],
                "attempt_id": int(finished["id"]),
                "equivalence_key": eq_key,
                "env_digest": env_digest,
                "clean": actual_clean,
                "log": str(log_path),
                "role": norm_role,
            }
            if leader_fut is not None and not leader_fut.done():
                leader_fut.set_result(outcome)
            return outcome
        except asyncio.CancelledError:
            if leader_fut is not None and not leader_fut.done():
                leader_fut.cancel()
            raise
        except BaseException as exc:
            if leader_fut is not None and not leader_fut.done():
                leader_fut.set_exception(exc)
            raise
        finally:
            if leader_fut is not None and inflight_map.get(inflight_key) is leader_fut:
                inflight_map.pop(inflight_key, None)

    async def _run_baseline_shell_check(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        step_id: str,
        cmd_str: str,
        base_sha: str,
        live_run: dict[str, Any],
        cancel_event: asyncio.Event,
    ) -> dict[str, Any]:
        """Run one baseline preflight shell check through the FIFO checks slot (isolated from review cycles)."""
        from runweld.engine.supervisor import (
            LOST_CHECK,
            DaemonPaused,
            is_unstarted_dispatch,
            run_shell_check,
            shell_check_result,
        )
        from runweld.factory.config import redact_secret_text
        from runweld.git_ops.verify import tracked_dirty_paths
        from runweld.workflow.baseline import write_baseline_log

        if cancel_event.is_set():
            raise asyncio.CancelledError
        tree = task_worktree_path(task_ref, st)
        if head_sha(tree) != base_sha or tracked_dirty_paths(tree):
            raise RunweldError(
                "baseline-dirty-base",
                f"baseline check `{step_id}` requires clean tracked worktree at base {base_sha[:12]}",
            )
        digest = sha256_text(f"{base_sha}\0{step_id}\0{cmd_str}")[:16]
        assignment = f"check-v11-baseline-{step_id}-{digest}"
        attempts = [
            a
            for a in db.list_attempts(task_ref.pk)
            if a["provider"] == "shell" and a["stage"] == "plan" and a["subkey"] == assignment
        ]
        attempt = attempts[-1] if attempts else None
        lost = sum(a["status"] == "stopped" and a["error"] == LOST_CHECK for a in attempts)
        if attempt is not None and attempt["error"] == LOST_CHECK and lost > 1:
            raise RunweldError("check-outcome-unknown", f"Baseline check #{attempt['id']} was lost after one retry")
        if attempt is not None and (
            is_unstarted_dispatch(attempt)
            or (attempt["status"] == "stopped" and attempt["error"] in (LOST_CHECK, "stopped by user"))
            or attempt.get("applied_at")
        ):
            attempt = None
        if attempt is not None and attempt["status"] in ("done", "failed"):
            result = shell_check_result(attempt, cmd=cmd_str, head=base_sha)
            if result.get("invalidated") is True or type(result.get("exit_code")) is not int:
                attempt = None
        new_attempt = attempt is None
        if attempt is None:
            from runweld.engine.slots import reserve_slot

            def reserve() -> dict[str, Any]:
                current = load_state(task_ref)
                if current["status"] != "active" or current["stage"] not in ("plan", "spec"):
                    raise RunweldError("check-stage-changed", "The workflow stage changed before baseline check admission")
                return db.insert_attempt(
                    task_ref.pk,
                    stage="plan",
                    subkey=assignment,
                    role="checks",
                    provider="shell",
                    model=cmd_str[:80],
                    status="running",
                    owner_pid=os.getpid(),
                )

            attempt = await reserve_slot(
                task_ref,
                kind="checks",
                stage="plan",
                role="checks",
                subkey=assignment,
                permit=lambda: self._dispatch_permit(task_ref),
                reserve=reserve,
                cancel=cancel_event,
            )
        logs_dir = task_ref.task_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        raw_log_path = logs_dir / f"attempt-{attempt['id']}.log"
        if new_attempt:
            with db.transaction() as conn:
                conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(raw_log_path), attempt["id"]))
            attempt["log_path"] = str(raw_log_path)
            self._emit("attempt.started", {"task_uid": task_ref.full_id, "attempt": attempt})

        try:
            finished = await run_shell_check(
                task_ref,
                attempt,
                cwd=tree,
                env=clean_subprocess_env(self._runner_env(task_ref, st, run_cfg=live_run)),
                log_path=raw_log_path,
                cmd=cmd_str,
                head=base_sha,
                launch=new_attempt,
                cancel=cancel_event,
                supervised=self.owner_kind == "supervisor",
            )
        except DaemonPaused:
            self._paused_dispatch.add(task_ref.full_id)
            raise
        except RunweldError as exc:
            if exc.code != "check-lost" or lost:
                raise
            return await self._run_baseline_shell_check(
                task_ref,
                st,
                step_id=step_id,
                cmd_str=cmd_str,
                base_sha=base_sha,
                live_run=live_run,
                cancel_event=cancel_event,
            )
        code = int(shell_check_result(finished, cmd=cmd_str, head=base_sha)["exit_code"])
        raw_text = raw_log_path.read_text(encoding="utf-8", errors="replace") if raw_log_path.is_file() else ""
        redacted_text = redact_secret_text(task_ref.project, raw_text)
        if raw_log_path.is_file() and redacted_text != raw_text:
            atomic_write_text(raw_log_path, redacted_text, mode=0o644)
        baseline_log = write_baseline_log(
            task_ref,
            step_id,
            f"$ {cmd_str}\nexit: {code}\n\n{redacted_text}",
        )
        self._emit("attempt.finished", {"task_uid": task_ref.full_id, "attempt": finished})
        return {
            "kind": "baseline_check",
            "step_id": step_id,
            "cmd": cmd_str,
            "exit_code": code,
            "output": redacted_text,
            "log_path": str(baseline_log),
            "attempt": finished,
        }
