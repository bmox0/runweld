"""Autonomous parallel async orchestrator for Runweld tasks (Phase DAG, Review, Judge, Land, Chat, Manager)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
from typing import Any, Awaitable, Callable

from runweld.cli.commands.build_review import (
    MAX_FIXES_PER_CYCLE,
    _open_fix,
    _open_round,
    _review_assignment,
    checks_satisfied,
    open_defects_and_failures,
    project_knowledge_lines,
)
from runweld.engine.machine import record_history
from runweld.engine.structured import (
    StructuredValidationError,
    extract_json_object,
    format_output_schema,
    format_repair_prompt,
    validate_handoff,
    validate_implementer_fix,
    validate_implementer_phase,
    validate_implementer_round,
    validate_judge,
    validate_lander,
    validate_planner_turn,
    validate_reviewer,
    validate_verifier,
)
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.factory.config import load_project_knowledge, read_local_secrets
from runweld.factory.models import TaskRef
from runweld.git_ops.verify import (
    changed_files_in_commit,
    commit_is_after_base,
    dirty_paths,
    git,
    git_common_dir,
    head_sha,
    path_inside_roots,
)
from runweld.git_ops.worktree import run_task_setup
from runweld.guides.loader import load_role_guide, load_stage_guide, package_repo_root
from runweld.prompts import render_prompt
from runweld.runners import DEFAULT_REGISTRY, RunEvent, RunRequest, RunResult, RunnerRegistry
from runweld.runners.base import clean_subprocess_env, resolve_binary, terminate_process_group
from runweld.state import db
from runweld.state.schema import resolve_role_executor, utc_now
from runweld.state.store import (
    TASK_RUN_FILENAME,
    atomic_write_text,
    effective_task_run,
    load_state,
    mutate_state,
    task_worktree_path,
)

BusListener = Callable[[dict[str, Any]], None]
StructuredValidator = Callable[[dict[str, Any], str], dict[str, Any]]
PostCheckFn = Callable[[dict[str, Any]], list[str] | Awaitable[list[str]]]


def _fmt_exec(ec: dict[str, Any]) -> str:
    parts = [str(ec.get("provider") or ""), str(ec.get("model") or "")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " / ".join(p for p in parts if p)


def _knowledge_block(project_knowledge: dict[str, Any]) -> str:
    return "\n".join(project_knowledge_lines(project_knowledge))


_SANDBOX_LINK_RE = re.compile(r"\]\(\s*sandbox:(/+)")


def _sanitize_guide_markdown(text: str) -> str:
    """Strip Codex-style `sandbox:/...` URL prefixes from Markdown file links."""
    return _SANDBOX_LINK_RE.sub(r"](\1", text)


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


def _format_history(messages: list[dict[str, Any]], *, limit: int = 20) -> str:
    if not messages:
        return ""
    lines = ["## Recent conversation"]
    for m in messages[-limit:]:
        who = "Human" if m["role"] == "user" else ("Assistant" if m["role"] == "assistant" else "System")
        lines.append(f"- **{who}** ({m.get('stage') or '-'}): {m['text']}")
    return "\n".join(lines)


def _build_state_summary(task_ref: TaskRef, st: dict[str, Any], attempts: list[dict[str, Any]]) -> str:
    phases = st.get("plan", {}).get("phases") or []
    lines = [
        f"- Task: `{task_ref.task_id}` ({task_ref.project.key})",
        f"- Status: `{st['status']}` · Stage: `{st['stage']}`",
        f"- Branch: `{st['branch']}` · Worktree: `{task_worktree_path(task_ref, st)}`",
    ]
    if st.get("build_blocker"):
        blk = st["build_blocker"]
        lines.append(f"- Active blocker: {blk.get('reason')} — {blk.get('question')}")
    if phases:
        lines.append("- Phases:")
        for ph in phases:
            lines.append(f"  - P{ph['n']} [{ph['status']}]: {ph['title']} (waits={ph.get('waits') or []})")
    cycles = (st.get("review") or {}).get("cycles") or []
    if cycles:
        c = cycles[-1]
        lines.append(
            f"- Latest review cycle #{c['id']}: gate={c['gate_level']}, checks={len(c.get('checks') or [])}, "
            f"reviews={len(c.get('reviews') or [])}, findings={len(c.get('findings') or [])}, fixes={len(c.get('fixes') or [])}"
        )
    verdicts = (st.get("judge") or {}).get("verdicts") or []
    if verdicts:
        v = verdicts[-1]
        lines.append(f"- Latest judge verdict: {v['kind']} (cycle {v.get('cycle')}) — {v.get('report', '')[:200]}")
    if attempts:
        lines.append(f"- Recent attempts ({len(attempts)} total):")
        for a in attempts[-8:]:
            lines.append(
                f"  - #{a['id']} [{a['status']}] {a['stage']}/{a['subkey'] or '-'} ({a['role']}: {a['provider']}/{a['model']})"
                + (f" — {a['error'][:120]}" if a.get("error") else "")
            )
    return "\n".join(lines)


def _infer_commits(
    tree: Path,
    before_head: str,
    *,
    allowed_roots: list[str] | None = None,
) -> list[str]:
    """Return commits made between `before_head` and HEAD, optionally filtered to a phase's territory."""
    proc = git("rev-list", "--reverse", f"{before_head}..HEAD", cwd=tree, check=False)
    if proc.returncode != 0:
        return []
    shas = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not allowed_roots:
        return shas
    matched: list[str] = []
    for sha in shas:
        changed = changed_files_in_commit(tree, sha)
        if changed and all(path_inside_roots(f, allowed_roots) for f in changed):
            matched.append(sha)
    return matched


class TaskOrchestrator:
    """Drives Runweld tasks asynchronously using pluggable CLI runners and full Inversion of Control."""

    def __init__(
        self,
        *,
        registry: RunnerRegistry | None = None,
        binary_overrides: dict[str, str] | None = None,
        max_parallel_phases: int = 3,
        max_parallel_tasks: int = 2,
        owner_kind: str = "cli",
    ) -> None:
        self.registry = registry or DEFAULT_REGISTRY
        self.binary_overrides = dict(binary_overrides or {})
        self.max_parallel_phases = max(1, int(max_parallel_phases))
        self.max_parallel_tasks = max(1, int(max_parallel_tasks))
        self.owner_kind = owner_kind
        self._listeners: list[BusListener] = []
        self._cancels: dict[str, asyncio.Event] = {}
        self._running: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._last_errors: dict[str, str] = {}
        self._task_sem = asyncio.Semaphore(self.max_parallel_tasks)

    def subscribe(self, fn: BusListener) -> Callable[[], None]:
        self._listeners.append(fn)

        def _unsub() -> None:
            if fn in self._listeners:
                self._listeners.remove(fn)

        return _unsub

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"type": event_type, "at": datetime.now(timezone.utc).isoformat(), **payload}
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:
                continue

    def recover(self) -> int:
        return db.mark_running_attempts_stopped(reason="daemon restarted", check_alive=True)

    def is_running(self, task_uid: str) -> bool:
        t = self._running.get(task_uid)
        return t is not None and not t.done()

    def has_live_process(self, task_ref: TaskRef) -> dict[str, Any] | None:
        st = load_state(task_ref)
        tree = task_worktree_path(task_ref, st)
        return db.has_live_task_process(task_ref.pk, worktree_path=str(tree))

    def stop_task(self, task_uid: str, *, task_pk: int | None = None) -> bool:
        ev = self._cancels.get(task_uid)
        if ev is not None:
            ev.set()
            self._emit("run.stopping", {"task_uid": task_uid})
            return True
        if task_pk is not None and db.stop_external_task_processes(task_pk):
            self._emit("run.stopping", {"task_uid": task_uid})
            self._emit("task.updated", {"task_uid": task_uid})
            return True
        return False

    async def shutdown(self, *, grace: float = 5.0) -> None:
        """Gracefully cancel in-flight tasks and wait for worker process groups to terminate."""
        for uid, ev in list(self._cancels.items()):
            ev.set()
            self._emit("run.stopping", {"task_uid": uid})
        pending = [t for t in list(self._running.values()) if not t.done()]
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=grace)
            except asyncio.TimeoutError:
                for t in pending:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    def _bin_runweld(self) -> str:
        return str((package_repo_root() / "bin" / "runweld").resolve())

    def _runner_env(self, task_ref: TaskRef, st: dict[str, Any]) -> dict[str, str]:
        bin_dir = str((package_repo_root() / "bin").resolve())
        cur_path = os.environ.get("PATH", "")
        path_val = f"{bin_dir}:{cur_path}" if bin_dir not in cur_path.split(":") else cur_path
        secrets = read_local_secrets(task_ref.project)
        local_env = secrets.get("env") if isinstance(secrets.get("env"), dict) else {}
        alloc = st.get("alloc") or {}
        env = {
            **{str(k): str(v) for k, v in local_env.items()},
            "PATH": path_val,
            "RUNWELD_PROJECT_KEY": task_ref.project.key,
            "RUNWELD_TASK_ID": task_ref.task_id,
            "RUNWELD_TASK_PATH": str(task_ref.task_dir),
            "RUNWELD_WORKTREE": str(task_worktree_path(task_ref, st)),
        }
        if alloc.get("port") is not None:
            env["RUNWELD_PORT"] = str(alloc["port"])
        if alloc.get("data_dir"):
            env["RUNWELD_DATA_DIR"] = str(alloc["data_dir"])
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
        cycle_id: int = 1,
        is_initial_review: bool | None = None,
        resume_session: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[dict[str, Any], RunResult]:
        run_cfg, _src, _drifted = effective_task_run(task_ref.task_dir, st)
        ec = resolve_role_executor(run_cfg, role, cycle_id=cycle_id, is_initial_review=is_initial_review)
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
        if not resolve_binary(runner.binary, bin_override):
            raise RunweldError(
                "missing-runner-binary",
                f"CLI binary `{bin_override or runner.binary}` for provider `{runner.name}` (role `{role}`) not found in PATH",
                "install the CLI or update executors via `runweld admin profile add|use` or `factory.toml`/`project.toml`",
            )

        logs_dir = task_ref.task_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        attempt = db.insert_attempt(
            task_ref.pk,
            stage=stage,
            subkey=subkey,
            role=role,
            provider=runner.name,
            model=model,
            effort=effort,
            status="running",
            session_id=resume_session or "",
            owner_pid=os.getpid(),
        )
        log_path = logs_dir / f"attempt-{attempt['id']}.log"
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(log_path), attempt["id"]))
        attempt["log_path"] = str(log_path)

        self._emit(
            "attempt.started",
            {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "attempt": attempt},
        )

        tree = task_worktree_path(task_ref, st)
        effective_full_access = False if read_only else (True if full_access is None else bool(full_access))
        add_dirs: list[str] = []
        raw_dirs: list[str] = [str(task_ref.task_dir)]
        if task_ref.project.factory.root.is_dir():
            raw_dirs.append(str(task_ref.project.factory.root))
        if not read_only:
            raw_dirs.extend(_worktree_git_writable_dirs(tree))
        for d in raw_dirs:
            if d and d not in add_dirs:
                add_dirs.append(d)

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

        req = RunRequest(
            prompt=prompt,
            cwd=tree if tree.is_dir() else task_ref.project.checkout,
            system_prompt=system_prompt,
            model=model or None,
            effort=effort or None,
            read_only=read_only,
            full_access=effective_full_access,
            add_dirs=add_dirs,
            resume_session=resume_session if runner.capabilities.supports_resume else None,
            env=self._runner_env(task_ref, st),
            binary_override=bin_override,
            cancel_event=cancel_event,
            on_spawn=on_spawn,
        )
        try:
            res = await runner.run(req, on_event=on_event)
        finally:
            log_handle.close()
            db.update_task_lease_worker(task_ref.pk, worker_pid=None, worker_pgid=None)

        final_status = "done" if res.ok else ("stopped" if res.stopped else "failed")
        summary = res.text.splitlines()[0][:180] if res.text else ""
        finished = db.finish_attempt(
            attempt["id"],
            status=final_status,
            input_tokens=res.usage.input_tokens,
            output_tokens=res.usage.output_tokens,
            cached_tokens=res.usage.cached_tokens,
            session_id=res.session_id or resume_session or "",
            summary=summary,
            error=res.error or "",
        )
        self._emit(
            "attempt.finished",
            {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "attempt": finished or attempt},
        )
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": task_ref.task_id})
        return finished or attempt, res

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
        cycle_id: int = 1,
        is_initial_review: bool | None = None,
        resume_session: str | None = None,
        cancel_event: asyncio.Event | None = None,
        max_repairs: int = 1,
        post_check: PostCheckFn | None = None,
    ) -> tuple[dict[str, Any], RunResult, dict[str, Any] | None]:
        """Run an agent attempt, extract & validate its structured JSON output, with bounded auto-repair."""
        current_prompt = prompt
        current_subkey = subkey
        resume_sid: str | None = resume_session
        last_attempt: dict[str, Any] = {}
        last_res = RunResult(ok=False, error="attempt did not run")

        for turn in range(max_repairs + 1):
            attempt, res = await self._run_agent_attempt(
                task_ref,
                st,
                stage=stage,
                subkey=current_subkey,
                role=role,
                prompt=current_prompt,
                read_only=read_only,
                full_access=full_access,
                cycle_id=cycle_id,
                is_initial_review=is_initial_review,
                resume_session=resume_sid,
                cancel_event=cancel_event,
            )
            last_attempt = attempt
            last_res = res

            if res.stopped or (cancel_event is not None and cancel_event.is_set()):
                return attempt, res, None
            if not res.ok:
                return attempt, res, None

            try:
                raw_obj = extract_json_object(res.text)
                parsed = validator(raw_obj, res.text)
                if post_check is not None:
                    post_res = post_check(parsed)
                    post_errors = await post_res if inspect.isawaitable(post_res) else post_res
                    if post_errors:
                        raise StructuredValidationError(list(post_errors), raw_text=res.text)
            except StructuredValidationError as exc:
                err_msg = f"{schema_kind} validation failed: {exc}"
                if turn < max_repairs:
                    self._emit(
                        "attempt.repairing",
                        {
                            "task_uid": task_ref.full_id,
                            "task_id": task_ref.task_id,
                            "stage": stage,
                            "subkey": subkey,
                            "attempt_id": attempt["id"],
                            "errors": exc.errors,
                        },
                    )
                    repair = format_repair_prompt(schema_kind, exc.errors, previous_output=res.text)
                    runner = self.registry.get(str(attempt.get("provider") or ""))
                    can_resume = bool(runner and runner.capabilities.supports_resume and res.session_id)
                    if can_resume:
                        resume_sid = res.session_id
                        current_prompt = repair
                    else:
                        resume_sid = None
                        brief_note = f"Original brief: `{brief_path}`\n\n" if brief_path else ""
                        current_prompt = f"{brief_note}{repair}"
                    current_subkey = f"{subkey}-repair-{turn + 1}"
                    continue

                failed_att = db.finish_attempt(
                    attempt["id"],
                    status="failed",
                    error=err_msg,
                )
                self._last_errors[task_ref.full_id] = err_msg
                return (
                    failed_att or attempt,
                    RunResult(
                        ok=False,
                        text=res.text,
                        usage=res.usage,
                        session_id=res.session_id,
                        error=err_msg,
                    ),
                    None,
                )

            saved_att = db.finish_attempt(
                attempt["id"],
                status="done",
                result_json=parsed,
            )
            return saved_att or attempt, res, parsed

        return last_attempt, last_res, None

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
        with mutate_state(task_ref) as mst:
            mst["build_blocker"] = blocker
            record_history(mst, f"{stage}.blocked", f"{subkey}: {blocker['reason']} — {blocker['question'][:120]}")
        if attempt_id is not None:
            db.finish_attempt(
                attempt_id,
                status="waiting_human",
                summary=f"blocked ({blocker['reason']}): {blocker['question'][:140]}",
                result_json=parsed,
            )
        self._emit(
            "task.blocked",
            {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "blocker": blocker},
        )
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": task_ref.task_id})
        return blocker

    def _clear_blocker(self, task_ref: TaskRef) -> None:
        st = load_state(task_ref)
        if st.get("build_blocker"):
            with mutate_state(task_ref) as mst:
                cur_blocker = mst.get("build_blocker")
                if isinstance(cur_blocker, dict) and cur_blocker.get("reason") == "max_auto_rounds":
                    judge = mst.setdefault("judge", {})
                    judge["auto_rounds_extra"] = int(judge.get("auto_rounds_extra") or 0) + 1
                mst["build_blocker"] = None
                record_history(mst, "build.unblocked", "resumed autonomous run")

    @staticmethod
    def _planner_session(st: dict[str, Any]) -> dict[str, Any]:
        raw = st.get("planner_session")
        if not isinstance(raw, dict):
            return {"stage": None, "session_id": "", "handoff_cursor_msg_id": 0, "handoff_count": 0}
        return {
            "stage": raw.get("stage"),
            "session_id": str(raw.get("session_id") or ""),
            "handoff_cursor_msg_id": int(raw.get("handoff_cursor_msg_id") or 0),
            "handoff_count": int(raw.get("handoff_count") or 0),
        }

    @staticmethod
    def _read_handoff_text(tdir: Path) -> str:
        hp = tdir / "handoff.md"
        if hp.is_file():
            return hp.read_text(encoding="utf-8", errors="replace").strip()
        return ""

    @staticmethod
    def _resolve_optional_artifact(task_ref: TaskRef, tree: Path, raw_path: str) -> str | None:
        p = Path(raw_path)
        if p.is_absolute():
            return str(p.resolve()) if p.is_file() else None
        for base in (task_ref.task_dir / "artifacts", task_ref.task_dir, tree, task_ref.project.checkout):
            cand = (base / p).resolve()
            if cand.is_file():
                return str(cand)
        return None

    async def session_turn(self, task_ref: TaskRef, user_text: str) -> dict[str, Any]:
        """Handle a single interactive session turn (IoC planner on stages 1-4, RO manager on stages 5-9)."""
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError(
                "task-closed",
                f"task `{task_ref.task_id}` is `{st['status']}` and cannot accept session turns",
            )
        stage = st["stage"]
        if stage in ("build", "review", "judge", "human-gate", "finish"):
            mgr = await self.ask_manager(task_ref, user_text)
            return {
                "ok": mgr["ok"],
                "stage": stage,
                "channel": "manager",
                "reply": mgr["message"]["text"],
                "ready_for_approval": False,
                "stage_action": None,
                "questions": [],
                "revision": None,
                "attempt": mgr["attempt"],
                "message": mgr["message"],
                "error": None if mgr["ok"] else mgr["message"]["text"],
            }

        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        env = self._runner_env(task_ref, st)

        # Auto-initialize stage on first turn so planner never has to run `runweld <stage> start`.
        if stage == "grill":
            if st["bug"] and st["discovery"]["bug"]["status"] == "pending":
                await self._run_cli(["grill", "bug", "start", tid], cwd=tree, env_extra=env)
                st = load_state(task_ref)
            elif not st["bug"] and st["discovery"]["grill"]["status"] == "pending":
                await self._run_cli(["grill", "start", tid], cwd=tree, env_extra=env)
                st = load_state(task_ref)
        elif stage == "prototype" and st["discovery"]["prototype"]["status"] == "pending":
            await self._run_cli(["prototype", "start", tid], cwd=tree, env_extra=env)
            st = load_state(task_ref)
        elif stage == "spec" and st["spec"]["status"] == "pending":
            await self._run_cli(["spec", "start", tid], cwd=tree, env_extra=env)
            st = load_state(task_ref)
        elif stage == "plan" and st["plan"]["status"] == "pending":
            await self._run_cli(["plan", "start", tid], cwd=tree, env_extra=env)
            st = load_state(task_ref)

        user_msg = db.insert_message(task_ref.pk, channel="chat", role="user", stage=stage, text=user_text.strip())
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": user_msg})

        ps = self._planner_session(st)
        resume_sid = ps["session_id"] if (ps["stage"] == stage and ps["session_id"]) else None
        all_chat = db.list_messages(task_ref.pk, channel="chat")
        prior_msgs = [
            m for m in all_chat
            if m["id"] < user_msg["id"] and m["id"] > ps["handoff_cursor_msg_id"] and m["role"] != "system"
        ]

        handoff_text = self._read_handoff_text(tdir)
        handoff_block = f"## Handoff from previous context\n\n{handoff_text}" if handoff_text else ""

        kn = load_project_knowledge(task_ref.project)
        guide_key = "grill-bug" if (stage == "grill" and st["bug"]) else stage
        try:
            stage_guide = load_stage_guide(guide_key)
        except RunweldError:
            stage_guide = ""

        prompt = render_prompt(
            "planner",
            task_id=tid,
            project=task_ref.project.key,
            goal=st["goal"],
            stage=stage,
            worktree=str(tree),
            branch=st["branch"],
            task_dir=str(tdir),
            spec_file=str(tdir / "spec.md"),
            plan_file=str(tdir / "plan.md"),
            summary_file=str(tdir / "summary.md"),
            run_file=str(tdir / TASK_RUN_FILENAME),
            knowledge_block=_knowledge_block(kn),
            handoff_block=handoff_block,
            stage_guide=stage_guide,
            conversation_history=_format_history(prior_msgs),
            user_message=user_text.strip(),
            output_instructions=format_output_schema("planner_turn", stage=stage, is_bug=bool(st["bug"])),
        )

        async def _post_check(parsed: dict[str, Any]) -> list[str]:
            errs: list[str] = []
            if parsed.get("artifact"):
                resolved = self._resolve_optional_artifact(task_ref, tree, parsed["artifact"])
                if resolved is None:
                    errs.append(f"artifact file `{parsed['artifact']}` does not exist on disk; create it or fix the path")
                else:
                    parsed["artifact"] = resolved

            if stage == "spec":
                spec_path = tdir / "spec.md"
                if not parsed.get("no_spec_changes") and spec_path.is_file():
                    spec_txt = spec_path.read_text(encoding="utf-8", errors="replace")
                    is_placeholder = "<!-- Write `none` if no product rules change" in spec_txt
                    if parsed["stage_action"] == "ready" or not is_placeholder:
                        code, out, err = await self._run_cli(["spec", "check", tid], cwd=tree, env_extra=env, check=False)
                        if code != 0:
                            detail = (err or out).strip()
                            errs.append(f"runweld spec check failed — fix `{spec_path}`:\n{detail}")
            elif stage == "plan":
                plan_path = tdir / "plan.md"
                if plan_path.is_file():
                    plan_txt = plan_path.read_text(encoding="utf-8", errors="replace")
                    is_placeholder = "<!-- " in plan_txt and "Territory: src/example/" in plan_txt
                    if parsed["stage_action"] == "ready" or not is_placeholder:
                        code, out, err = await self._run_cli(["plan", "compile", tid], cwd=tree, env_extra=env, check=False)
                        if code != 0:
                            detail = (err or out).strip()
                            errs.append(f"runweld plan compile failed — fix `{plan_path}`:\n{detail}")
                if parsed["stage_action"] == "ready" and not (tdir / "summary.md").is_file():
                    errs.append(f"stage_action is 'ready' but `{tdir / 'summary.md'}` does not exist — write <=350 words to `{tdir / 'summary.md'}`")
            return errs

        attempt, res, parsed = await self._run_structured_attempt(
            task_ref,
            st,
            stage=stage,
            subkey=f"session-{stage}",
            role="prototyper" if stage == "prototype" else "planner",
            schema_kind="planner_turn",
            prompt=prompt,
            validator=lambda d, r: validate_planner_turn(d, stage=stage, is_bug=bool(st["bug"]), raw_text=r),
            post_check=_post_check,
            read_only=False,
            resume_session=resume_sid,
        )

        if not res.ok or parsed is None:
            err_text = res.error or "planner runner failed"
            assistant_msg = db.insert_message(
                task_ref.pk,
                channel="chat",
                role="assistant",
                stage=stage,
                text=f"Error: {err_text}",
                meta={"attempt_id": attempt.get("id"), "ok": False},
            )
            self._emit("message.created", {"task_uid": task_ref.full_id, "message": assistant_msg})
            return {
                "ok": False,
                "stage": stage,
                "channel": "chat",
                "reply": assistant_msg["text"],
                "ready_for_approval": False,
                "stage_action": None,
                "questions": [],
                "revision": None,
                "attempt": attempt,
                "message": assistant_msg,
                "error": err_text,
            }

        # Persist planner session id and sync structured stage fields into SQLite state.
        new_sid = res.session_id or resume_sid or ""
        with mutate_state(task_ref) as mst:
            cur_ps = self._planner_session(mst)
            cur_ps["stage"] = stage
            cur_ps["session_id"] = new_sid
            mst["planner_session"] = cur_ps

            if stage == "grill":
                bucket = mst["discovery"]["bug"] if mst["bug"] else mst["discovery"]["grill"]
                if parsed.get("settled"):
                    bucket["result"] = parsed["settled"]
                old_qs = [q for q in (bucket.get("questions") or []) if isinstance(q, str) and q.strip()]
                new_qs = list(parsed.get("questions") or [])
                if old_qs and not new_qs:
                    qa = bucket.setdefault("qa", [])
                    settled_ans = (parsed.get("settled") or user_text).strip()
                    for q in old_qs:
                        qa.append({"question": q, "answer": settled_ans})
                bucket["questions"] = new_qs
                if mst["bug"]:
                    if parsed.get("repro_command"):
                        bucket["command"] = parsed["repro_command"]
                    if parsed.get("artifact"):
                        bucket["artifact"] = parsed["artifact"]
                record_history(mst, "grill.save", f"questions={len(new_qs)}")
            elif stage == "prototype":
                bucket = mst["discovery"]["prototype"]
                if parsed.get("settled"):
                    bucket["result"] = parsed["settled"]
                if parsed.get("artifact"):
                    bucket["artifact"] = parsed["artifact"]
                old_qs = [q for q in (bucket.get("questions") or []) if isinstance(q, str) and q.strip()]
                new_qs = list(parsed.get("questions") or [])
                if old_qs and not new_qs:
                    qa = bucket.setdefault("qa", [])
                    settled_ans = (parsed.get("settled") or user_text).strip()
                    for q in old_qs:
                        qa.append({"question": q, "answer": settled_ans})
                bucket["questions"] = new_qs
                record_history(mst, "prototype.save", f"questions={len(new_qs)}")
            elif stage == "spec":
                if parsed.get("no_spec_changes"):
                    mst["spec"]["none"] = True
                    if parsed.get("settled"):
                        mst["spec"]["none_reason"] = parsed["settled"]

        st_after = load_state(task_ref)
        ready_for_approval = False
        revision: str | None = None
        if stage == "grill":
            if st_after["bug"]:
                b = st_after["discovery"]["bug"]
                ready_for_approval = bool(
                    parsed["stage_action"] == "ready"
                    and not b.get("questions")
                    and b.get("command")
                    and b.get("artifact")
                )
            else:
                g = st_after["discovery"]["grill"]
                ready_for_approval = bool(parsed["stage_action"] == "ready" and not g.get("questions"))
        elif stage == "prototype":
            p = st_after["discovery"]["prototype"]
            ready_for_approval = bool(parsed["stage_action"] == "ready" and not p.get("questions") and p.get("artifact"))
        elif stage == "spec":
            ready_for_approval = bool(st_after["spec"].get("checked_digest") or st_after["spec"].get("none"))
        elif stage == "plan":
            if st_after["plan"].get("compiled_digest") and (tdir / "summary.md").is_file():
                code, out, _err = await self._run_cli(["plan", "review", tid, "--json"], cwd=tree, env_extra=env, check=False)
                if code == 0 and out.strip():
                    revision = json.loads(out).get("revision")
                    ready_for_approval = True

        assistant_msg = db.insert_message(
            task_ref.pk,
            channel="chat",
            role="assistant",
            stage=stage,
            text=parsed["reply"],
            meta={
                "attempt_id": attempt["id"],
                "ok": True,
                "stage_action": parsed["stage_action"],
                "ready_for_approval": ready_for_approval,
                "questions": parsed["questions"],
                "revision": revision,
            },
        )
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": assistant_msg})
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
        return {
            "ok": True,
            "stage": stage,
            "channel": "chat",
            "reply": parsed["reply"],
            "ready_for_approval": ready_for_approval,
            "stage_action": parsed["stage_action"],
            "questions": parsed["questions"],
            "revision": revision,
            "attempt": attempt,
            "message": assistant_msg,
            "error": None,
        }

    async def generate_handoff(
        self,
        task_ref: TaskRef,
        *,
        to_stage: str | None = None,
        reason: str = "manual",
    ) -> dict[str, Any]:
        """Synthesize `<task>/handoff.md` in read-only mode and reset planner context into a fresh session."""
        st = load_state(task_ref)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        from_stage = st["stage"]
        target_stage = to_stage or from_stage
        tree = task_worktree_path(task_ref, st)
        ps = self._planner_session(st)

        all_chat = db.list_messages(task_ref.pk, channel="chat")
        recent_msgs = [
            m for m in all_chat
            if m["id"] > ps["handoff_cursor_msg_id"] and m["role"] != "system"
        ]
        existing_handoff = self._read_handoff_text(tdir) or "(none yet)"
        kn = load_project_knowledge(task_ref.project)
        prompt = render_prompt(
            "handoff",
            task_id=tid,
            project=task_ref.project.key,
            goal=st["goal"],
            from_stage=from_stage,
            to_stage=target_stage,
            worktree=str(tree),
            task_dir=str(tdir),
            knowledge_block=_knowledge_block(kn),
            existing_handoff=existing_handoff,
            conversation_history=_format_history(recent_msgs, limit=40) or "(no new messages)",
            output_instructions=format_output_schema("handoff"),
        )

        next_count = ps["handoff_count"] + 1
        attempt, res, parsed = await self._run_structured_attempt(
            task_ref,
            st,
            stage=from_stage,
            subkey=f"handoff-{next_count}",
            role="planner",
            schema_kind="handoff",
            prompt=prompt,
            validator=lambda d, r: validate_handoff(d, raw_text=r),
            read_only=True,
            resume_session=ps["session_id"] or None,
        )
        if not res.ok or parsed is None:
            err = res.error or "handoff generation failed"
            return {
                "ok": False,
                "path": str(tdir / "handoff.md"),
                "summary": "",
                "from_stage": from_stage,
                "to_stage": target_stage,
                "handoff_count": ps["handoff_count"],
                "attempt": attempt,
                "error": err,
            }

        handoff_path = tdir / "handoff.md"
        atomic_write_text(handoff_path, parsed["handoff_markdown"].rstrip() + "\n")
        sys_msg = db.insert_message(
            task_ref.pk,
            channel="chat",
            role="system",
            stage=from_stage,
            text=f"Handoff #{next_count} saved ({parsed['summary']}). Planner context reset for fresh session.",
            meta={"handoff_count": next_count, "from_stage": from_stage, "to_stage": target_stage, "reason": reason},
        )
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": sys_msg})

        with mutate_state(task_ref) as mst:
            mst["planner_session"] = {
                "stage": target_stage,
                "session_id": "",
                "handoff_cursor_msg_id": int(sys_msg["id"]),
                "handoff_count": next_count,
            }
            record_history(mst, "session.handoff", f"{from_stage} -> {target_stage} ({reason}): {parsed['summary'][:100]}")

        payload = {
            "ok": True,
            "path": str(handoff_path),
            "summary": parsed["summary"],
            "from_stage": from_stage,
            "to_stage": target_stage,
            "handoff_count": next_count,
            "attempt": attempt,
            "error": None,
        }
        self._emit("task.handoff", {"task_uid": task_ref.full_id, "task_id": tid, **payload})
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
        return payload

    async def approve_stage(
        self,
        task_ref: TaskRef,
        *,
        by: str = "Human",
        words: str = "Approved",
        auto_run: bool = False,
        none: bool = False,
        reason: str | None = None,
        artifact: str | None = None,
        repro_command: str | None = None,
        revision: str | None = None,
        do_handoff: bool = True,
    ) -> dict[str, Any]:
        """Stage-aware human approval with always-on handoff between discovery/spec/plan stages."""
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError("task-closed", f"task `{task_ref.task_id}` is `{st['status']}`")
        stage = st["stage"]
        tid = task_ref.task_id
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        handoff_res: dict[str, Any] | None = None
        run_res: dict[str, Any] | None = None

        if stage == "grill":
            next_stage = "spec" if st["discovery"]["prototype"]["status"] == "skipped" else "prototype"
            if st["bug"]:
                if st["discovery"]["bug"]["status"] == "pending":
                    await self._run_cli(["grill", "bug", "start", tid], cwd=tree, env_extra=env)
                    st = load_state(task_ref)
                cmd = repro_command or st["discovery"]["bug"].get("command")
                art = artifact or st["discovery"]["bug"].get("artifact")
                if not cmd or not art:
                    raise RunweldError(
                        "missing-bug-evidence",
                        "bug grill approval requires both reproduction command (`--command`) and red-test artifact (`--artifact`)",
                    )
                if do_handoff:
                    handoff_res = await self.generate_handoff(task_ref, to_stage=next_stage, reason="stage-transition")
                    if not handoff_res["ok"]:
                        raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
                res_txt = reason or (handoff_res["summary"] if handoff_res else None) or st["discovery"]["bug"].get("result") or words
                _c, out, _e = await self._run_cli(
                    [
                        "grill",
                        "bug",
                        "done",
                        tid,
                        "--result",
                        res_txt,
                        "--command",
                        cmd,
                        "--artifact",
                        art,
                        "--by",
                        by,
                        "--words",
                        words,
                        "--json",
                    ],
                    cwd=tree,
                    env_extra=env,
                )
                cli_res = json.loads(out) if out.strip() else {}
            else:
                if st["discovery"]["grill"]["status"] == "pending":
                    await self._run_cli(["grill", "start", tid], cwd=tree, env_extra=env)
                    st = load_state(task_ref)
                if do_handoff:
                    handoff_res = await self.generate_handoff(task_ref, to_stage=next_stage, reason="stage-transition")
                    if not handoff_res["ok"]:
                        raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
                res_txt = reason or (handoff_res["summary"] if handoff_res else None) or st["discovery"]["grill"].get("result") or words
                _c, out, _e = await self._run_cli(
                    ["grill", "done", tid, "--result", res_txt, "--by", by, "--words", words, "--json"],
                    cwd=tree,
                    env_extra=env,
                )
                cli_res = json.loads(out) if out.strip() else {}
        elif stage == "prototype":
            if st["discovery"]["prototype"]["status"] == "pending":
                await self._run_cli(["prototype", "start", tid], cwd=tree, env_extra=env)
                st = load_state(task_ref)
            art = artifact or st["discovery"]["prototype"].get("artifact")
            if do_handoff:
                handoff_res = await self.generate_handoff(task_ref, to_stage="spec", reason="stage-transition")
                if not handoff_res["ok"]:
                    raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
            res_txt = reason or (handoff_res["summary"] if handoff_res else None) or st["discovery"]["prototype"].get("result") or words
            args = ["prototype", "done", tid, "--result", res_txt, "--by", by, "--words", words, "--json"]
            if art:
                args.extend(["--artifact", art])
            _c, out, _e = await self._run_cli(args, cwd=tree, env_extra=env)
            cli_res = json.loads(out) if out.strip() else {}
        elif stage == "spec":
            use_none = bool(none) or (bool(st["spec"].get("none")) and not st["spec"].get("checked_digest"))
            args = ["spec", "approve", tid, "--by", by, "--words", words, "--json"]
            if use_none:
                args.extend(["--none", "--reason", reason or st["spec"].get("none_reason") or "No lasting product rules change"])
            _c, out, _e = await self._run_cli(args, cwd=tree, env_extra=env)
            cli_res = json.loads(out) if out.strip() else {}
            if do_handoff:
                handoff_res = await self.generate_handoff(task_ref, to_stage="plan", reason="stage-transition")
                if not handoff_res["ok"]:
                    raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
        elif stage == "plan":
            if revision:
                rev = str(revision).strip()
            else:
                _c, rev_out, _e = await self._run_cli(["plan", "review", tid, "--json"], cwd=tree, env_extra=env)
                rev = json.loads(rev_out)["revision"]
            _c, out, _e = await self._run_cli(
                ["plan", "approve", tid, "--revision", rev, "--by", by, "--words", words, "--json"],
                cwd=tree,
                env_extra=env,
            )
            cli_res = json.loads(out) if out.strip() else {}
            with mutate_state(task_ref) as mst:
                cur_ps = self._planner_session(mst)
                cur_ps["stage"] = "build"
                cur_ps["session_id"] = ""
                mst["planner_session"] = cur_ps
            if auto_run:
                run_res = await self.drive_task(task_ref)
        elif stage == "human-gate":
            hg_args = ["human-gate", "accept", tid, "--by", by, "--words", words, "--json"]
            if revision:
                hg_args.extend(["--page-revision", str(revision).strip()])
            _c, out, _e = await self._run_cli(
                hg_args,
                cwd=tree,
                env_extra=env,
            )
            cli_res = json.loads(out) if out.strip() else {}
        else:
            raise RunweldError(
                "not-approvable",
                f"stage `{stage}` does not have a human approval checkpoint",
                f"run `runweld next {tid}` to see what is due now",
            )

        final_st = load_state(task_ref)
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
        return {
            "ok": True if (run_res is None or run_res.get("ok")) else False,
            "approved_stage": stage,
            "stage": final_st["stage"],
            "handoff": handoff_res,
            "result": cli_res,
            "run": run_res,
        }

    async def skip_stage(
        self,
        task_ref: TaskRef,
        *,
        reason: str = "Skipped",
        by: str = "Human",
        words: str | None = None,
    ) -> dict[str, Any]:
        """Skip an optional discovery stage (`grill` feature or `prototype`) with explicit human attribution."""
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError("task-closed", f"task `{task_ref.task_id}` is `{st['status']}`")
        stage = st["stage"]
        tid = task_ref.task_id
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        clean_by = (by or "").strip() or "Human"
        clean_words = (words or "").strip() or (reason or "").strip() or "Skipped"
        clean_reason = (reason or "").strip() or clean_words

        if stage == "grill":
            if st["bug"]:
                raise RunweldError("cannot-skip-bug", "bug tasks cannot skip `grill bug`")
            _c, out, _e = await self._run_cli(
                ["grill", "skip", tid, "--by", clean_by, "--words", clean_words, "--reason", clean_reason, "--json"],
                cwd=tree,
                env_extra=env,
            )
        elif stage == "prototype":
            _c, out, _e = await self._run_cli(
                ["prototype", "skip", tid, "--by", clean_by, "--words", clean_words, "--reason", clean_reason, "--json"],
                cwd=tree,
                env_extra=env,
            )
        else:
            raise RunweldError(
                "not-skippable",
                f"stage `{stage}` cannot be skipped",
                "only optional feature `grill` and `prototype` stages can be skipped",
            )

        cli_res = json.loads(out) if out.strip() else {}
        final_st = load_state(task_ref)
        with mutate_state(task_ref) as mst:
            cur_ps = self._planner_session(mst)
            cur_ps["stage"] = final_st["stage"]
            cur_ps["session_id"] = ""
            mst["planner_session"] = cur_ps
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
        return {
            "ok": True,
            "skipped_stage": stage,
            "stage": final_st["stage"],
            "result": cli_res,
        }

    async def ask_manager(self, task_ref: TaskRef, user_text: str) -> dict[str, Any]:
        """Read-only manager assistant that answers questions about task progress, diffs, and logs."""
        st = load_state(task_ref)
        stage = st["stage"]
        user_msg = db.insert_message(task_ref.pk, channel="manager", role="user", stage=stage, text=user_text.strip())
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": user_msg})

        history = db.list_messages(task_ref.pk, channel="manager")
        attempts = db.list_attempts(task_ref.pk)
        kn = load_project_knowledge(task_ref.project)
        prompt = render_prompt(
            "manager",
            task_id=task_ref.task_id,
            project=task_ref.project.key,
            goal=st["goal"],
            status=st["status"],
            stage=stage,
            worktree=str(task_worktree_path(task_ref, st)),
            branch=st["branch"],
            task_dir=str(task_ref.task_dir),
            knowledge_block=_knowledge_block(kn),
            state_summary=_build_state_summary(task_ref, st, attempts),
            conversation_history=_format_history(history[:-1]),
            user_message=user_text.strip(),
        )
        attempt, res = await self._run_agent_attempt(
            task_ref,
            st,
            stage=stage,
            subkey="manager",
            role="manager",
            prompt=prompt,
            read_only=True,
        )
        reply_text = res.text.strip() if res.ok else f"Error: {res.error}"
        assistant_msg = db.insert_message(
            task_ref.pk,
            channel="manager",
            role="assistant",
            stage=stage,
            text=reply_text,
            meta={"attempt_id": attempt["id"], "ok": res.ok},
        )
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": assistant_msg})
        return {"ok": res.ok, "attempt": attempt, "message": assistant_msg}

    async def _run_shell_check(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        *,
        cycle_id: int,
        cmd_str: str,
        cur_head: str,
        cancel_event: asyncio.Event,
    ) -> dict[str, Any]:
        tree = task_worktree_path(task_ref, st)
        attempt = db.insert_attempt(
            task_ref.pk,
            stage="review",
            subkey=f"check-c{cycle_id}",
            role="checks",
            provider="shell",
            model=cmd_str[:80],
            status="running",
            owner_pid=os.getpid(),
        )
        logs_dir = task_ref.task_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / f"attempt-{attempt['id']}.log"
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(log_path), attempt["id"]))
        attempt["log_path"] = str(log_path)
        self._emit("attempt.started", {"task_uid": task_ref.full_id, "attempt": attempt})

        env = clean_subprocess_env(self._runner_env(task_ref, st))
        proc = await asyncio.create_subprocess_shell(
            cmd_str,
            cwd=str(tree),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        if proc.pid is not None:
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = proc.pid
            db.update_attempt_process(attempt["id"], worker_pid=proc.pid, worker_pgid=pgid)
            db.update_task_lease_worker(task_ref.pk, worker_pid=proc.pid, worker_pgid=pgid)

        async def _watch() -> None:
            await cancel_event.wait()
            await terminate_process_group(proc)

        watcher = asyncio.create_task(_watch())
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=600.0)
            output = out_b.decode("utf-8", "replace")
            code = int(proc.returncode or 0)
        except asyncio.TimeoutError:
            await terminate_process_group(proc)
            output = "check timed out"
            code = 124
        finally:
            watcher.cancel()

        log_path.write_text(output, encoding="utf-8")
        result_payload = {"cmd": cmd_str, "exit_code": code, "head": cur_head}
        finished = db.finish_attempt(
            attempt["id"],
            status="done" if code == 0 else ("stopped" if cancel_event.is_set() else "failed"),
            summary=f"exit {code}: {cmd_str[:120]}",
            error="" if code == 0 else output[-400:],
            result_json=result_payload,
        )
        self._emit("attempt.finished", {"task_uid": task_ref.full_id, "attempt": finished or attempt})
        if not cancel_event.is_set():
            await self._run_cli(
                [
                    "review",
                    "checks",
                    "record",
                    task_ref.task_id,
                    "--cmd",
                    cmd_str,
                    "--exit",
                    str(code),
                    "--head",
                    cur_head,
                    "--log",
                    str(log_path),
                ],
                cwd=tree,
                env_extra=self._runner_env(task_ref, st),
                check=True,
            )
        return {"kind": "check", "cmd": cmd_str, "exit": code}

    async def _drive_build_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 5 (`build`) using pure IoC structured outputs."""
        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        env = self._runner_env(task_ref, st)
        if not (st.get("alloc") or {}).get("setup_done"):
            run_task_setup(task_ref, st, preview=False)
            with mutate_state(task_ref) as mst:
                mst["alloc"] = st["alloc"]
            st = load_state(task_ref)
            env = self._runner_env(task_ref, st)

        kn = load_project_knowledge(task_ref.project)
        kn_block = _knowledge_block(kn)

        rnd = _open_round(st)
        if rnd:
            if not rnd.get("report"):
                before_head = head_sha(tree)
                ec = resolve_role_executor(st["run"], "implementer")
                note_lines = [
                    f"- Note #{n['n']} [{n['cause']}]: {n['text']}"
                    for n in st["notes"]
                    if n["n"] in rnd["notes"]
                ]
                human_note_ids = [
                    n["n"]
                    for n in st["notes"]
                    if n["n"] in rnd["notes"] and n["author"] == "human" and not n.get("source")
                ]
                brief_path = tdir / "briefs" / f"round-{rnd['n']}.md"
                prompt = render_prompt(
                    "implementer-round",
                    task_id=tid,
                    round_n=rnd["n"],
                    round_kind=rnd["kind"],
                    executor=_fmt_exec(ec),
                    worktree=str(tree),
                    branch=st["branch"],
                    knowledge_block=kn_block,
                    conflict_block=f"- **Conflict:** {rnd['conflict']}" if rnd.get("conflict") else "",
                    items_block="\n".join(note_lines or ["- Resolve the merge conflict and verify behavior."]),
                    output_instructions=format_output_schema("implementer_round", human_note_ids=human_note_ids),
                    role_guide=load_role_guide("implementer").strip(),
                )
                atomic_write_text(brief_path, prompt)

                def _check_round_post(parsed: dict[str, Any]) -> list[str]:
                    if parsed["status"] == "blocked":
                        return []
                    errs: list[str] = []
                    dirty = dirty_paths(tree)
                    if dirty:
                        errs.append(f"worktree has uncommitted changes ({', '.join(dirty[:5])}); commit or discard them")
                    if not parsed["commits"]:
                        parsed["commits"] = _infer_commits(tree, before_head)
                    return errs

                attempt, res, parsed = await self._run_structured_attempt(
                    task_ref,
                    st,
                    stage="build",
                    subkey=f"round-{rnd['n']}",
                    role="implementer",
                    schema_kind="implementer_round",
                    prompt=prompt,
                    brief_path=brief_path,
                    validator=lambda d, r: validate_implementer_round(d, human_note_ids=human_note_ids, raw_text=r),
                    post_check=_check_round_post,
                    read_only=False,
                    cancel_event=cancel,
                )
                if res.stopped or cancel.is_set():
                    return "stopped"
                if not res.ok or parsed is None:
                    self._last_errors[task_ref.full_id] = res.error or "round implementer failed"
                    return "failed"
                if parsed["status"] == "blocked":
                    self._record_blocker(
                        task_ref,
                        stage="build",
                        subkey=f"round-{rnd['n']}",
                        parsed=parsed,
                        attempt_id=attempt["id"],
                    )
                    return "waiting_human"

                for nid_str, src_val in (parsed.get("note_sources") or {}).items():
                    await self._run_cli(
                        ["human-gate", "note", "edit", str(nid_str), tid, "--source", src_val],
                        cwd=tree,
                        env_extra=env,
                    )
                rep_args = ["build", "round", "report", tid, "--became", parsed["became"]]
                for sha in parsed.get("commits") or []:
                    rep_args.extend(["--commit", sha])
                await self._run_cli(rep_args, cwd=tree, env_extra=env)

            await self._run_cli(["build", "round", "done", tid], cwd=tree, env_extra=env)
            return "continue"

        phases = st["plan"]["phases"]
        done_nums = {p["n"] for p in phases if p["status"] == "done"}
        if phases and len(done_nums) == len(phases):
            await self._run_cli(["review", "start", tid], cwd=tree, env_extra=env)
            return "continue"

        ready_nums: list[int] = []
        for ph in phases:
            if ph["status"] == "in progress" and not ph.get("report"):
                ready_nums.append(ph["n"])
            elif ph["status"] == "waiting" and all(w in done_nums for w in ph["waits"]):
                ready_nums.append(ph["n"])

        closed_any = False
        for ph in phases:
            if ph["status"] == "in progress" and ph.get("report"):
                await self._run_cli(["build", "phase", "done", str(ph["n"]), tid], cwd=tree, env_extra=env)
                closed_any = True
        if closed_any and not ready_nums:
            return "continue"
        if not ready_nums:
            return "failed"

        batch = ready_nums[: self.max_parallel_phases]
        configured_phase_checks = list((st["run"].get("checks") or {}).get("phase") or [])
        ec = resolve_role_executor(st["run"], "implementer")
        role_guide = load_role_guide("implementer").strip()

        # Start waiting phases and write IoC prompts sequentially before parallel dispatch
        prepared: list[tuple[int, dict[str, Any], Path, str]] = []
        for n in batch:
            cur_st = load_state(task_ref)
            ph = next(p for p in cur_st["plan"]["phases"] if p["n"] == n)
            if ph["status"] == "waiting":
                await self._run_cli(["build", "phase", "start", str(n), tid], cwd=tree, env_extra=env)
                cur_st = load_state(task_ref)
                ph = next(p for p in cur_st["plan"]["phases"] if p["n"] == n)
            brief_path = tdir / "briefs" / f"phase-{n}.md"
            prompt = render_prompt(
                "implementer-phase",
                task_id=tid,
                phase_n=n,
                phase_title=ph["title"],
                executor=_fmt_exec(ec),
                worktree=str(tree),
                branch=cur_st["branch"],
                territory=", ".join(ph["territory"]),
                grants=", ".join(ph.get("grants") or []) or "none",
                spec_file=str(tdir / "spec.md"),
                plan_file=str(tdir / "plan.md"),
                knowledge_block=kn_block,
                phase_checks=", ".join(configured_phase_checks) or "none",
                note_block="",
                output_instructions=format_output_schema("implementer_phase", configured_checks=configured_phase_checks),
                role_guide=role_guide,
            )
            atomic_write_text(brief_path, prompt)
            prepared.append((n, ph, brief_path, prompt))

        st_now = load_state(task_ref)
        before_head = head_sha(tree)

        async def _run_one_phase(
            phase_n: int,
            ph: dict[str, Any],
            brief_path: Path,
            prompt: str,
        ) -> tuple[int, dict[str, Any], RunResult, dict[str, Any] | None]:
            allowed_roots = list(ph["territory"]) + list(ph.get("grants") or [])

            def _check_phase_post(parsed: dict[str, Any]) -> list[str]:
                if parsed["status"] == "blocked":
                    return []
                errs: list[str] = []
                dirty = [p for p in dirty_paths(tree) if path_inside_roots(p, allowed_roots)]
                if dirty:
                    errs.append(
                        f"uncommitted files remain in Phase {phase_n} territory ({', '.join(dirty[:5])}); "
                        "commit or discard changes inside your territory"
                    )
                commits = list(parsed.get("commits") or [])
                if not commits:
                    commits = _infer_commits(tree, before_head, allowed_roots=allowed_roots)
                    parsed["commits"] = commits
                if not commits:
                    errs.append(
                        f"no commits found for Phase {phase_n} on branch `{st_now['branch']}` after {st_now['base'][:12]} "
                        "inside your territory; commit your changes and include the commit SHA(s) in `commits`"
                    )
                    return errs
                for sha in commits:
                    try:
                        if not commit_is_after_base(tree, st_now["base"], sha):
                            errs.append(f"commit {sha} is not on branch `{st_now['branch']}` after base {st_now['base'][:12]}")
                            continue
                        for changed in changed_files_in_commit(tree, sha):
                            if not path_inside_roots(changed, allowed_roots):
                                errs.append(
                                    f"commit {sha[:12]} touched `{changed}`, outside Phase {phase_n} territory ({allowed_roots}); "
                                    "revert out-of-territory edits or return status='blocked' with reason='needs_grant'"
                                )
                    except RunweldError as exc:
                        errs.append(exc.message)
                return errs

            att, res, parsed = await self._run_structured_attempt(
                task_ref,
                st_now,
                stage="build",
                subkey=f"phase-{phase_n}",
                role="implementer",
                schema_kind="implementer_phase",
                prompt=prompt,
                brief_path=brief_path,
                validator=lambda d, r: validate_implementer_phase(d, configured_checks=configured_phase_checks, raw_text=r),
                post_check=_check_phase_post,
                read_only=False,
                cancel_event=cancel,
            )
            return phase_n, att, res, parsed

        results = await asyncio.gather(*[_run_one_phase(n, ph, bp, pr) for n, ph, bp, pr in prepared])
        if cancel.is_set() or any(r.stopped for _n, _att, r, _p in results):
            return "stopped"

        blocked_item: tuple[int, dict[str, Any], dict[str, Any]] | None = None
        failed_error: str | None = None

        for phase_n, att, res, parsed in results:
            if not res.ok or parsed is None:
                if not failed_error:
                    failed_error = f"phase {phase_n} failed: {res.error}"
                continue
            if parsed["status"] == "blocked":
                if blocked_item is None:
                    blocked_item = (phase_n, att, parsed)
                continue

            for dec in parsed.get("decisions") or []:
                await self._run_cli(
                    [
                        "build",
                        "decision",
                        tid,
                        "--phase",
                        str(phase_n),
                        "--question",
                        dec["question"],
                        "--from",
                        dec["source"],
                        "--answer",
                        dec["answer"],
                        "--why",
                        dec["why"],
                        "--cost",
                        dec["cost"],
                        "--by",
                        "implementer",
                    ],
                    cwd=tree,
                    env_extra=env,
                )

            rep_args = ["build", "phase", "report", str(phase_n), tid, "--became", parsed["became"]]
            for sha in parsed["commits"]:
                rep_args.extend(["--commit", sha])
            for cmd_key, outcome in (parsed.get("checks") or {}).items():
                rep_args.extend(["--check", cmd_key, outcome])
            if parsed.get("interfaces"):
                rep_args.extend(["--interfaces", parsed["interfaces"]])
            await self._run_cli(rep_args, cwd=tree, env_extra=env)
            await self._run_cli(["build", "phase", "done", str(phase_n), tid], cwd=tree, env_extra=env)

        if blocked_item is not None:
            phase_n, att, parsed = blocked_item
            self._record_blocker(
                task_ref,
                stage="build",
                subkey=f"phase-{phase_n}",
                parsed=parsed,
                phase=phase_n,
                attempt_id=att["id"],
            )
            return "waiting_human"
        if failed_error is not None:
            self._last_errors[task_ref.full_id] = failed_error
            return "failed"
        return "continue"

    async def _drive_review_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 6 (`review`): fast checks + RO reviewer, fix loop, then deferred verifier."""
        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        env = self._runner_env(task_ref, st)
        cycle = st["review"]["cycles"][-1]
        cur_head = head_sha(tree)
        kn = load_project_knowledge(task_ref.project)
        kn_block = _knowledge_block(kn)

        fix = _open_fix(cycle)
        if fix:
            if not fix.get("report"):
                before_head = head_sha(tree)
                ec = resolve_role_executor(st["run"], "implementer")
                brief_path = tdir / "briefs" / f"fix-c{cycle['id']}-{fix['n']}.md"
                prompt = render_prompt(
                    "implementer-fix",
                    task_id=tid,
                    cycle_id=cycle["id"],
                    fix_n=fix["n"],
                    executor=_fmt_exec(ec),
                    worktree=str(tree),
                    branch=st["branch"],
                    knowledge_block=kn_block,
                    items_block="\n".join(f"- `{i['id']}` ({i['kind']}): {i['summary']}" for i in fix["items"]),
                    output_instructions=format_output_schema("implementer_fix"),
                    role_guide=load_role_guide("implementer").strip(),
                )
                atomic_write_text(brief_path, prompt)

                def _check_fix_post(parsed: dict[str, Any]) -> list[str]:
                    if parsed["status"] == "blocked":
                        return []
                    errs: list[str] = []
                    dirty = dirty_paths(tree)
                    if dirty:
                        errs.append(f"worktree has uncommitted changes ({', '.join(dirty[:5])}); commit or discard them")
                    if not parsed["commits"]:
                        parsed["commits"] = _infer_commits(tree, before_head)
                    return errs

                attempt, res, parsed = await self._run_structured_attempt(
                    task_ref,
                    st,
                    stage="review",
                    subkey=f"fix-c{cycle['id']}-{fix['n']}",
                    role="implementer",
                    schema_kind="implementer_fix",
                    prompt=prompt,
                    brief_path=brief_path,
                    validator=lambda d, r: validate_implementer_fix(d, raw_text=r),
                    post_check=_check_fix_post,
                    read_only=False,
                    cycle_id=cycle["id"],
                    cancel_event=cancel,
                )
                if res.stopped or cancel.is_set():
                    return "stopped"
                if not res.ok or parsed is None:
                    self._last_errors[task_ref.full_id] = res.error or "fix implementer failed"
                    return "failed"
                if parsed["status"] == "blocked":
                    self._record_blocker(
                        task_ref,
                        stage="review",
                        subkey=f"fix-c{cycle['id']}-{fix['n']}",
                        parsed=parsed,
                        attempt_id=attempt["id"],
                    )
                    return "waiting_human"

                rep_args = ["review", "fix", "report", tid, "--became", parsed["became"]]
                for sha in parsed.get("commits") or []:
                    rep_args.extend(["--commit", sha])
                await self._run_cli(rep_args, cwd=tree, env_extra=env)

            await self._run_cli(["review", "fix", "done", tid], cwd=tree, env_extra=env)
            return "continue"

        all_chk, missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)
        exp_assign, exp_range = _review_assignment(st, cycle, cur_head)
        verdicts = st["judge"].get("verdicts") or []
        last_v = verdicts[-1] if verdicts else None
        ev_owed = (
            last_v
            if (
                isinstance(last_v, dict)
                and last_v.get("kind") == "evidence-owed"
                and last_v.get("cycle") == cycle["id"]
                and last_v.get("head") == cur_head
            )
            else None
        )
        ev_at = str(ev_owed.get("at") or "") if ev_owed else ""

        if ev_owed and ev_owed.get("owed") == "reviewer":
            prior_rev = ev_owed.get("prior_reviews")
            reviews_pool = (
                cycle.get("reviews", [])[int(prior_rev) :]
                if isinstance(prior_rev, int)
                else [r for r in cycle.get("reviews", []) if str(r.get("at") or "") > ev_at]
            )
            reviewed = any(r["assignment"] == exp_assign and r["range"] == exp_range for r in reviews_pool)
        else:
            reviewed = any(r["assignment"] == exp_assign and r["range"] == exp_range for r in cycle.get("reviews", []))

        auto_cases = [c for c in st["plan"]["done_cases"] if not c["manual"]] if cycle["gate_level"] == "normal" else []
        if ev_owed and ev_owed.get("owed") == "verify":
            owed_case_ids = {int(c) for c in (ev_owed.get("cases") or []) if str(c).isdigit()}
            target_cases = [c for c in st["plan"]["done_cases"] if c["n"] in owed_case_ids] if owed_case_ids else auto_cases
            prior_res = ev_owed.get("prior_results")
            results_pool = (
                cycle.get("results", [])[int(prior_res) :]
                if isinstance(prior_res, int)
                else [r for r in cycle.get("results", []) if str(r.get("at") or "") > ev_at]
            )
            rec_cases = {r["case"] for r in results_pool if r.get("head") == cur_head}
            missing_case_objs = [c for c in target_cases if c["n"] not in rec_cases]
        else:
            rec_cases = {r["case"] for r in cycle.get("results", []) if r.get("head") == cur_head}
            missing_case_objs = [c for c in auto_cases if c["n"] not in rec_cases]
        missing_cases = [c["n"] for c in missing_case_objs]

        # Phase A: run fast shell checks and read-only reviewer in parallel first;
        # defer heavy E2E verifier until checks + reviewer are clean (or fix budget is exhausted).
        fast_jobs: list[Awaitable[dict[str, Any]]] = []
        for cmd_str in missing_chk:
            fast_jobs.append(
                self._run_shell_check(task_ref, st, cycle_id=cycle["id"], cmd_str=cmd_str, cur_head=cur_head, cancel_event=cancel)
            )

        if not reviewed:
            is_initial = cycle["id"] == 1 and not [f for f in cycle["fixes"] if f["status"] == "done"]
            tier = "primary" if is_initial else "secondary"
            ec = resolve_role_executor(st["run"], "reviewer", cycle_id=cycle["id"], is_initial_review=is_initial)
            r_brief_path = tdir / "briefs" / f"reviewer-{exp_assign}.md"
            r_prompt = render_prompt(
                "reviewer",
                task_id=tid,
                assignment=exp_assign,
                tier=tier,
                executor=_fmt_exec(ec),
                worktree=str(tree),
                branch=st["branch"],
                commit_range=exp_range,
                spec_file=str(tdir / "spec.md"),
                plan_file=str(tdir / "plan.md"),
                knowledge_block=kn_block,
                output_instructions=format_output_schema("reviewer"),
                role_guide=load_role_guide("reviewer").strip(),
            )
            atomic_write_text(r_brief_path, r_prompt)

            async def _do_review() -> dict[str, Any]:
                _att, res, parsed = await self._run_structured_attempt(
                    task_ref,
                    st,
                    stage="review",
                    subkey=f"review-{exp_assign}",
                    role="reviewer",
                    schema_kind="reviewer",
                    prompt=r_prompt,
                    brief_path=r_brief_path,
                    validator=lambda d, r: validate_reviewer(d, raw_text=r),
                    read_only=True,
                    cycle_id=cycle["id"],
                    is_initial_review=is_initial,
                    cancel_event=cancel,
                )
                return {"kind": "reviewer", "assignment": exp_assign, "range": exp_range, "res": res, "parsed": parsed}

            fast_jobs.append(_do_review())

        if fast_jobs:
            outcomes = await asyncio.gather(*fast_jobs)
            if cancel.is_set():
                return "stopped"
            for o in outcomes:
                res = o.get("res")
                if isinstance(res, RunResult):
                    if res.stopped:
                        return "stopped"
                    if not res.ok or o.get("parsed") is None:
                        self._last_errors[task_ref.full_id] = res.error or f"{o.get('kind')} runner failed"
                        return "failed"

            # Record structured reviewer findings/completion sequentially (no SQLite lock contention)
            for o in outcomes:
                if o.get("kind") == "reviewer":
                    parsed = o["parsed"]
                    for f in parsed.get("findings") or []:
                        f_args = [
                            "review",
                            "finding",
                            tid,
                            "--assignment",
                            o["assignment"],
                            "--range",
                            o["range"],
                            "--kind",
                            f["kind"],
                            "--text",
                            f["text"],
                        ]
                        if f.get("where"):
                            f_args.extend(["--where", f["where"]])
                        if f.get("source"):
                            f_args.extend(["--source", f["source"]])
                        if f.get("again"):
                            f_args.extend(["--again", f["again"]])
                        await self._run_cli(f_args, cwd=tree, env_extra=env)
                    await self._run_cli(
                        ["review", "complete", tid, "--assignment", o["assignment"], "--range", o["range"]],
                        cwd=tree,
                        env_extra=env,
                    )
            return "continue"

        open_items = open_defects_and_failures(st, cycle, cur_head)
        if open_items and len(cycle["fixes"]) < MAX_FIXES_PER_CYCLE:
            await self._run_cli(["review", "fix", "start", tid], cwd=tree, env_extra=env)
            return "continue"
        if failed_req:
            self._last_errors[task_ref.full_id] = f"mandatory check(s) failed: {', '.join(failed_req)}"
            return "failed"

        # Phase B: checks + reviewer are clean (or fix budget exhausted); run deferred E2E verifier once on this HEAD.
        if missing_cases:
            artifacts_dir = tdir / "artifacts"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            v_ec = resolve_role_executor(st["run"], "verifier")
            v_brief_path = tdir / "briefs" / f"verify-cycle-{cycle['id']}.md"
            case_lines = [f"- Case #{c['n']}: {c['text']}" for c in missing_case_objs]
            v_prompt = render_prompt(
                "verifier",
                task_id=tid,
                cycle_id=cycle["id"],
                executor=_fmt_exec(v_ec),
                worktree=str(tree),
                head=cur_head,
                artifacts_dir=str(artifacts_dir),
                knowledge_block=kn_block,
                output_instructions=format_output_schema("verifier", expected_cases=missing_cases),
                cases_block="\n".join(case_lines),
            )
            atomic_write_text(v_brief_path, v_prompt)
            search_roots = [artifacts_dir, tdir, tree, task_ref.project.checkout]

            _att, v_res, v_parsed = await self._run_structured_attempt(
                task_ref,
                st,
                stage="review",
                subkey=f"verify-c{cycle['id']}",
                role="verifier",
                schema_kind="verifier",
                prompt=v_prompt,
                brief_path=v_brief_path,
                validator=lambda d, r: validate_verifier(
                    d,
                    expected_cases=missing_cases,
                    search_roots=search_roots,
                    raw_text=r,
                ),
                read_only=False,
                full_access=True,
                cycle_id=cycle["id"],
                cancel_event=cancel,
            )
            if cancel.is_set() or v_res.stopped:
                return "stopped"
            if not v_res.ok or v_parsed is None:
                self._last_errors[task_ref.full_id] = v_res.error or "verifier runner failed"
                return "failed"

            for item in v_parsed.get("results") or []:
                v_args = [
                    "review",
                    "verify",
                    "result",
                    tid,
                    "--cycle",
                    str(cycle["id"]),
                    "--head",
                    cur_head,
                    "--case",
                    str(item["case"]),
                    "--outcome",
                    item["outcome"],
                ]
                if item.get("capture"):
                    v_args.extend(["--capture", item["capture"]])
                if item.get("detail"):
                    v_args.extend(["--detail", item["detail"]])
                if item.get("width") and str(item["width"]).isdigit():
                    v_args.extend(["--width", str(item["width"])])
                await self._run_cli(v_args, cwd=tree, env_extra=env)
            return "continue"

        pq = st["judge"].get("pending_question")
        if pq and not pq.get("answer"):
            return "waiting_human"

        return await self._drive_judge_step(task_ref, st, cancel)

    async def _drive_judge_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute Stage 7 (RO `judge` + hybrid `land` with `lander`) and stop cleanly at `human-gate`."""
        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        env = self._runner_env(task_ref, st)
        pq = st["judge"].get("pending_question")
        if pq and not pq.get("answer"):
            return "waiting_human"

        cycle = st["review"]["cycles"][-1]
        cur_head = head_sha(tree)
        verdicts = st["judge"].get("verdicts") or []
        last = verdicts[-1] if verdicts else None
        same_scope = bool(last and last.get("cycle") == cycle["id"] and last.get("head") == cur_head)
        # Re-judge after human answered a pending question OR after owed evidence was collected.
        needs_verdict = (not same_scope) or (last is not None and last.get("kind") in ("question", "evidence-owed"))
        kn = load_project_knowledge(task_ref.project)
        kn_block = _knowledge_block(kn)

        if needs_verdict:
            prior_ev_owed = sum(
                1
                for v in verdicts
                if isinstance(v, dict)
                and v.get("cycle") == cycle["id"]
                and v.get("head") == cur_head
                and v.get("kind") == "evidence-owed"
            )
            substantive = [v for v in verdicts if v["kind"] != "evidence-owed"]
            is_first = len(substantive) == 0
            open_items = open_defects_and_failures(st, cycle, cur_head)
            open_item_ids = [i["id"] for i in open_items]
            ec = resolve_role_executor(st["run"], "judge")
            verdict_seq = len(verdicts) + 1
            j_subkey = f"judge-c{cycle['id']}" if verdict_seq == 1 else f"judge-c{cycle['id']}-v{verdict_seq}"
            j_brief_path = tdir / "briefs" / f"judge-cycle-{cycle['id']}.md"
            j_prompt = render_prompt(
                "judge",
                task_id=tid,
                cycle_id=cycle["id"],
                executor=_fmt_exec(ec),
                worktree=str(tree),
                branch=st["branch"],
                head=cur_head,
                gate_level=cycle["gate_level"],
                spec_file=str(tdir / "spec.md"),
                plan_file=str(tdir / "plan.md"),
                knowledge_block=kn_block,
                question_answer_block=(f"- **Human answer to question:** {pq['answer']}" if pq and pq.get("answer") else ""),
                note_block="",
                items_block="\n".join([f"- `{i['id']}` ({i['kind']}): {i['summary']}" for i in open_items] or ["- None"]),
                output_instructions=format_output_schema("judge", is_first=is_first, open_item_ids=open_item_ids),
                role_guide=load_role_guide("judge").strip(),
            )
            atomic_write_text(j_brief_path, j_prompt)

            attempt, res, parsed = await self._run_structured_attempt(
                task_ref,
                st,
                stage="judge",
                subkey=j_subkey,
                role="judge",
                schema_kind="judge",
                prompt=j_prompt,
                brief_path=j_brief_path,
                validator=lambda d, r: validate_judge(d, is_first=is_first, open_item_ids=open_item_ids, raw_text=r),
                read_only=True,
                cycle_id=cycle["id"],
                cancel_event=cancel,
            )
            if res.stopped or cancel.is_set():
                return "stopped"
            if not res.ok or parsed is None:
                self._last_errors[task_ref.full_id] = res.error or "judge runner failed"
                return "failed"

            v_kind = parsed["verdict"]
            if v_kind == "evidence-owed" and prior_ev_owed >= 2:
                self._last_errors[task_ref.full_id] = "judge repeatedly requested evidence-owed on the same HEAD"
                return "failed"
            v_args = ["judge", "verdict", v_kind, tid, "--report", parsed["report"]]
            if v_kind == "evidence-owed":
                v_args.extend(["--owed", parsed["owed"]])
                for c_num in parsed.get("cases") or []:
                    v_args.extend(["--case", str(c_num)])
            else:
                if is_first or parsed.get("predicted"):
                    engine_name = str(attempt.get("provider") or ec.get("provider") or "runweld")
                    v_args.extend(["--engine", engine_name])
                    if parsed.get("predicted"):
                        v_args.extend(["--predicted", parsed["predicted"]])
                for dec in parsed.get("decisions") or []:
                    v_args.extend(["--decide", dec["id"], dec["action"], dec["reason"]])
                if v_kind == "round":
                    for note in parsed.get("notes") or []:
                        v_args.extend(["--note", note["text"], note["cause"]])
                    if parsed.get("question"):
                        v_args.extend(["--question", parsed["question"]])
                elif v_kind == "question":
                    v_args.extend(["--question", parsed["question"]])

            await self._run_cli(v_args, cwd=tree, env_extra=env)
            st = load_state(task_ref)
            verdicts = st["judge"].get("verdicts") or []
            last = verdicts[-1] if verdicts else None

        if not last:
            self._last_errors[task_ref.full_id] = "judge finished without recording a verdict"
            return "failed"
        if last["kind"] == "question":
            return "waiting_human"
        if last["kind"] == "evidence-owed":
            return "continue"
        if last["kind"] == "round" and not last.get("stopped"):
            prior_judge_rounds = sum(
                1 for v in verdicts[:-1] if isinstance(v, dict) and v.get("kind") == "round" and not v.get("stopped")
            )
            max_auto = factory_config.factory_max_auto_rounds(task_ref.project.factory) + int(
                (st.get("judge") or {}).get("auto_rounds_extra") or 0
            )
            if prior_judge_rounds >= max_auto:
                self._record_blocker(
                    task_ref,
                    stage="judge",
                    subkey=f"judge-c{cycle['id']}",
                    parsed={
                        "reason": "max_auto_rounds",
                        "question": (
                            f"Judge requested another fix round after {prior_judge_rounds} automatic round(s) "
                            f"(limit={max_auto}): {str(last.get('report') or '')[:240]}. "
                            f"Resume with `runweld run {tid}` to grant one more round, or override with "
                            f"`runweld judge verdict pass {tid}`."
                        ),
                    },
                    attempt_id=None,
                )
                return "waiting_human"
            await self._run_cli(["build", "round", "start", tid], cwd=tree, env_extra=env)
            return "continue"

        # pass or stopped -> land backup -> lander (shape commits + write human review guide) -> land verify -> human-gate
        backups = st["judge"]["land"]["backups"]
        has_backup = any(
            (b.get("verdict_head") or b.get("head")) == last["head"] and (b.get("cycle") in (None, last["cycle"]))
            for b in backups
        )
        if not has_backup:
            await self._run_cli(["judge", "land", "backup", tid], cwd=tree, env_extra=env)
            st = load_state(task_ref)

        fin_cfg = st["run"].get("finish") or {}
        fin_how = str(fin_cfg.get("how") or "ff-only")
        fin_target = str(fin_cfg.get("target") or "main")
        require_merge_message = fin_how != "ff-only"

        lander_ec = resolve_role_executor(st["run"], "lander")
        if cycle["gate_level"] == "small":
            manual_cases = list(st["plan"].get("done_cases") or [])
        else:
            manual_cases = [c for c in (st["plan"].get("done_cases") or []) if c.get("manual")]
        manual_cases_block = "\n".join(f"- Case #{c['n']}: {c['text']}" for c in manual_cases) or "- None"
        decisions_block = (
            "\n".join(
                f"- `{d['id']}` ({d.get('by') or 'agent'}): {d['question']} -> {d['answer']} (why: {d['why']}; cost: {d['cost']})"
                for d in (st.get("decisions") or [])
            )
            or "- None"
        )
        land_brief_path = tdir / "briefs" / f"land-cycle-{cycle['id']}.md"
        land_prompt = render_prompt(
            "lander",
            task_id=tid,
            goal=st["goal"],
            executor=_fmt_exec(lander_ec),
            worktree=str(tree),
            branch=st["branch"],
            base_sha=st["base"],
            head=last["head"],
            finish_how=fin_how,
            finish_target=fin_target,
            spec_file=str(tdir / "spec.md"),
            plan_file=str(tdir / "plan.md"),
            knowledge_block=kn_block,
            verdict_summary=last.get("report") or "Passed verification.",
            manual_cases_block=manual_cases_block,
            decisions_block=decisions_block,
            output_instructions=format_output_schema("lander", require_merge_message=require_merge_message),
        )
        atomic_write_text(land_brief_path, land_prompt)

        _l_att, l_res, l_parsed = await self._run_structured_attempt(
            task_ref,
            st,
            stage="judge",
            subkey=f"land-c{cycle['id']}",
            role="lander",
            schema_kind="lander",
            prompt=land_prompt,
            brief_path=land_brief_path,
            validator=lambda d, r: validate_lander(d, require_merge_message=require_merge_message, raw_text=r),
            read_only=False,
            cycle_id=cycle["id"],
            cancel_event=cancel,
        )
        if l_res.stopped or cancel.is_set():
            return "stopped"
        if not l_res.ok or l_parsed is None:
            self._last_errors[task_ref.full_id] = l_res.error or "lander runner failed"
            return "failed"

        try:
            await self._run_cli(["judge", "land", "verify", tid], cwd=tree, env_extra=env)
        except RunweldError as exc:
            # Never run git reset --hard over uncommitted files; only auto-revert a clean mismatched tree.
            if dirty_paths(tree):
                self._last_errors[task_ref.full_id] = (
                    f"land verify failed (worktree has uncommitted changes; skipped auto-revert to avoid data loss): {exc.message}"
                )
            else:
                await self._run_cli(["judge", "land", "revert", tid], cwd=tree, env_extra=env, check=False)
                self._last_errors[task_ref.full_id] = f"land verify failed (reverted to backup): {exc.message}"
            return "failed"

        st_hg = load_state(task_ref)
        if st_hg["stage"] == "human-gate" and not st_hg["human_gate"].get("page"):
            msg_args: list[str] = []
            if l_parsed.get("merge_message"):
                msg_args = ["--message", l_parsed["merge_message"]]
            elif require_merge_message:
                msg_args = ["--message", f"{st_hg['id']}: {st_hg['goal'][:72]}"]
            clean_guide = _sanitize_guide_markdown(l_parsed["guide"])
            await self._run_cli(
                ["human-gate", "page", "write", tid, "--guide", clean_guide, *msg_args],
                cwd=tree,
                env_extra=env,
            )
        return "waiting_human"

    async def drive_task(self, task_ref: TaskRef) -> dict[str, Any]:
        """Autonomously drive an approved task through build -> review -> judge -> land until human-gate or stop."""
        uid = task_ref.full_id
        current = asyncio.current_task()
        existing = self._running.get(uid)
        if existing is not None and existing is not current and not existing.done():
            return {"ok": False, "outcome": "already_running", "task_uid": uid}

        st0 = load_state(task_ref)
        tree0 = task_worktree_path(task_ref, st0)
        acquired, holder = db.acquire_task_lease(
            task_ref.pk,
            owner_pid=os.getpid(),
            owner_kind=self.owner_kind,
            worktree_path=str(tree0),
        )
        if not acquired:
            if current is not None and self._running.get(uid) is current:
                self._running.pop(uid, None)
            return {"ok": False, "outcome": "already_running", "task_uid": uid, "holder": holder}

        if current is not None:
            self._running[uid] = current
        cancel = asyncio.Event()
        self._cancels[uid] = cancel
        self._last_errors.pop(uid, None)
        self._clear_blocker(task_ref)
        self._emit("run.started", {"task_uid": uid, "task_id": task_ref.task_id})
        outcome = "waiting_human"
        error = ""

        try:
            async with self._task_sem:
                while not cancel.is_set():
                    st = load_state(task_ref)
                    if st["status"] != "active":
                        outcome = st["status"]
                        break
                    stage = st["stage"]
                    if stage in ("grill", "prototype", "spec", "plan", "human-gate", "finish"):
                        outcome = "waiting_human"
                        break
                    if stage == "build":
                        step = await self._drive_build_step(task_ref, st, cancel)
                    elif stage == "review":
                        step = await self._drive_review_step(task_ref, st, cancel)
                    elif stage == "judge":
                        step = await self._drive_judge_step(task_ref, st, cancel)
                    else:
                        outcome = "waiting_human"
                        break

                    if step == "continue":
                        continue
                    outcome = step
                    if step == "failed" and not error:
                        error = self._last_errors.pop(uid, "")
                    break
        except RunweldError as exc:
            outcome = "failed"
            error = exc.message
        except Exception as exc:
            outcome = "failed"
            error = str(exc)
        finally:
            self._cancels.pop(uid, None)
            if current is None or self._running.get(uid) is current:
                self._running.pop(uid, None)
            db.release_task_lease(task_ref.pk, owner_pid=os.getpid())

        final_st = load_state(task_ref)
        result = {
            "ok": outcome in ("waiting_human", "merged", "completed"),
            "outcome": outcome,
            "task_uid": uid,
            "task_id": task_ref.task_id,
            "stage": final_st["stage"],
            "status": final_st["status"],
            "error": error or None,
        }
        self._emit("run.finished", result)
        self._emit("task.updated", {"task_uid": uid, "task_id": task_ref.task_id})
        return result

    def start_background(self, task_ref: TaskRef) -> asyncio.Task[dict[str, Any]]:
        uid = task_ref.full_id
        existing = self._running.get(uid)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(self.drive_task(task_ref))
        self._running[uid] = task
        return task
