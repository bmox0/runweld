"""Autonomous parallel async orchestrator for Runweld tasks (Phase DAG, Review, Judge, Chat, Manager)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Callable

from runweld.cli.commands.build_review import (
    MAX_FIXES_PER_CYCLE,
    _open_fix,
    _open_round,
    _review_assignment,
    checks_satisfied,
    open_defects_and_failures,
)
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge, read_local_secrets
from runweld.factory.models import TaskRef
from runweld.git_ops.verify import head_sha
from runweld.git_ops.worktree import run_task_setup
from runweld.guides.loader import load_stage_guide, package_repo_root
from runweld.prompts import render_prompt
from runweld.runners import DEFAULT_REGISTRY, RunEvent, RunRequest, RunResult, RunnerRegistry
from runweld.runners.base import clean_subprocess_env, terminate_process_group
from runweld.state import db
from runweld.state.schema import resolve_role_executor
from runweld.state.store import (
    TASK_RUN_FILENAME,
    effective_task_run,
    load_state,
    mutate_state,
    task_worktree_path,
)

BusListener = Callable[[dict[str, Any]], None]


def _knowledge_block(project_knowledge: dict[str, Any]) -> str:
    lines: list[str] = []
    if project_knowledge.get("agents_path"):
        lines.append(f"- **Project AGENTS.md:** `{project_knowledge['agents_path']}`")
    if project_knowledge.get("shared_lessons_path"):
        lines.append(f"- **Shared lessons:** `{project_knowledge['shared_lessons_path']}`")
    if project_knowledge.get("lessons_path"):
        lines.append(f"- **Project lessons:** `{project_knowledge['lessons_path']}`")
    if project_knowledge.get("local_secrets_path"):
        keys = ", ".join(project_knowledge.get("local_secret_env_keys") or []) or "none"
        lines.append(f"- **Local secrets env keys:** {keys}")
    return "\n".join(lines)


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


class TaskOrchestrator:
    """Drives Runweld tasks asynchronously using pluggable CLI runners and the SQLite state machine."""

    def __init__(
        self,
        *,
        registry: RunnerRegistry | None = None,
        binary_overrides: dict[str, str] | None = None,
        max_parallel_phases: int = 3,
        max_parallel_tasks: int = 2,
    ) -> None:
        self.registry = registry or DEFAULT_REGISTRY
        self.binary_overrides = dict(binary_overrides or {})
        self.max_parallel_phases = max(1, int(max_parallel_phases))
        self.max_parallel_tasks = max(1, int(max_parallel_tasks))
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
        return db.mark_running_attempts_stopped(reason="daemon restarted")

    def is_running(self, task_uid: str) -> bool:
        t = self._running.get(task_uid)
        return t is not None and not t.done()

    def stop_task(self, task_uid: str) -> bool:
        ev = self._cancels.get(task_uid)
        if ev is not None:
            ev.set()
            self._emit("run.stopping", {"task_uid": task_uid})
            return True
        return False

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
        )
        log_path = logs_dir / f"attempt-{attempt['id']}.log"
        # Update log_path immediately so UI can tail it live
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(log_path), attempt["id"]))
        attempt["log_path"] = str(log_path)

        self._emit(
            "attempt.started",
            {"task_uid": task_ref.full_id, "task_id": task_ref.task_id, "attempt": attempt},
        )

        tree = task_worktree_path(task_ref, st)
        add_dirs = [str(task_ref.task_dir)]
        if task_ref.project.factory.root.is_dir():
            add_dirs.append(str(task_ref.project.factory.root))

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

        req = RunRequest(
            prompt=prompt,
            cwd=tree if tree.is_dir() else task_ref.project.checkout,
            system_prompt=system_prompt,
            model=model or None,
            effort=effort or None,
            read_only=read_only,
            add_dirs=add_dirs,
            resume_session=resume_session if runner.capabilities.supports_resume else None,
            env=self._runner_env(task_ref, st),
            binary_override=self.binary_overrides.get(runner.name),
            cancel_event=cancel_event,
        )
        try:
            res = await runner.run(req, on_event=on_event)
        finally:
            log_handle.close()

        final_status = "done" if res.ok else ("stopped" if res.stopped else "failed")
        summary = (res.text.splitlines()[0][:180] if res.text else "")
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

    async def send_chat(self, task_ref: TaskRef, user_text: str) -> dict[str, Any]:
        """Handle an interactive turn with the planner agent on grill/prototype/spec/plan."""
        st = load_state(task_ref)
        stage = st["stage"]
        user_msg = db.insert_message(task_ref.pk, channel="chat", role="user", stage=stage, text=user_text.strip())
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": user_msg})

        history = db.list_messages(task_ref.pk, channel="chat")
        prev_attempts = [a for a in db.list_attempts(task_ref.pk) if a["role"] == "planner" and a.get("session_id")]
        resume_sid = prev_attempts[-1]["session_id"] if prev_attempts else None

        kn = load_project_knowledge(task_ref.project)
        try:
            stage_guide = load_stage_guide(stage)
        except RunweldError:
            stage_guide = ""

        prompt = render_prompt(
            "planner",
            task_id=task_ref.task_id,
            project=task_ref.project.key,
            goal=st["goal"],
            stage=stage,
            worktree=str(task_worktree_path(task_ref, st)),
            branch=st["branch"],
            task_dir=str(task_ref.task_dir),
            spec_file=str(task_ref.task_dir / "spec.md"),
            plan_file=str(task_ref.task_dir / "plan.md"),
            run_file=str(task_ref.task_dir / TASK_RUN_FILENAME),
            knowledge_block=_knowledge_block(kn),
            stage_guide=stage_guide,
            conversation_history=_format_history(history[:-1]),
            user_message=user_text.strip(),
        )
        attempt, res = await self._run_agent_attempt(
            task_ref,
            st,
            stage=stage,
            subkey="chat",
            role="planner",
            prompt=prompt,
            read_only=False,
            resume_session=resume_sid,
        )
        reply_text = res.text.strip() if res.ok else f"Error: {res.error}"
        assistant_msg = db.insert_message(
            task_ref.pk,
            channel="chat",
            role="assistant",
            stage=load_state(task_ref)["stage"],
            text=reply_text,
            meta={"attempt_id": attempt["id"], "ok": res.ok},
        )
        self._emit("message.created", {"task_uid": task_ref.full_id, "message": assistant_msg})
        return {"ok": res.ok, "attempt": attempt, "message": assistant_msg}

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
        finished = db.finish_attempt(
            attempt["id"],
            status="done" if code == 0 else ("stopped" if cancel_event.is_set() else "failed"),
            summary=f"exit {code}: {cmd_str[:120]}",
            error="" if code == 0 else output[-400:],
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
        return {"cmd": cmd_str, "exit": code}

    async def _drive_build_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 5 (`build`). Returns 'continue' | 'waiting_human' | 'failed' | 'stopped'."""
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        if not (st.get("alloc") or {}).get("setup_done"):
            info = run_task_setup(task_ref, st, preview=False)
            with mutate_state(task_ref) as mst:
                mst["alloc"] = st["alloc"]
            st = load_state(task_ref)
            env = self._runner_env(task_ref, st)

        rnd = _open_round(st)
        if rnd:
            if not rnd.get("report"):
                _c, out, _e = await self._run_cli(["build", "round", "brief", task_ref.task_id, "--json"], cwd=tree, env_extra=env)
                brief_path = Path(json.loads(out)["brief"])
                brief_text = brief_path.read_text(encoding="utf-8")
                _att, res = await self._run_agent_attempt(
                    task_ref,
                    st,
                    stage="build",
                    subkey=f"round-{rnd['n']}",
                    role="implementer",
                    prompt=f"Read and execute this round brief completely, then run its report command:\n\n{brief_text}",
                    read_only=False,
                    cancel_event=cancel,
                )
                if res.stopped or cancel.is_set():
                    return "stopped"
                if not res.ok:
                    self._last_errors[task_ref.full_id] = res.error or "round implementer failed"
                    return "failed"
            st2 = load_state(task_ref)
            rnd2 = _open_round(st2)
            if not rnd2 or not rnd2.get("report"):
                self._last_errors[task_ref.full_id] = "round implementer finished without recording a report"
                return "failed"
            await self._run_cli(["build", "round", "done", task_ref.task_id], cwd=tree, env_extra=env)
            return "continue"

        phases = st["plan"]["phases"]
        done_nums = {p["n"] for p in phases if p["status"] == "done"}
        if phases and len(done_nums) == len(phases):
            await self._run_cli(["review", "start", task_ref.task_id], cwd=tree, env_extra=env)
            return "continue"

        # Collect ready phases + already in-progress phases without reports
        ready_nums: list[int] = []
        for ph in phases:
            if ph["status"] == "in progress" and not ph.get("report"):
                ready_nums.append(ph["n"])
            elif ph["status"] == "waiting" and all(w in done_nums for w in ph["waits"]):
                ready_nums.append(ph["n"])

        # Close any already-reported in-progress phases first
        closed_any = False
        for ph in phases:
            if ph["status"] == "in progress" and ph.get("report"):
                await self._run_cli(["build", "phase", "done", str(ph["n"]), task_ref.task_id], cwd=tree, env_extra=env)
                closed_any = True
        if closed_any and not ready_nums:
            return "continue"
        if not ready_nums:
            return "failed"

        batch = ready_nums[: self.max_parallel_phases]
        # Start waiting phases and generate briefs sequentially (fast SQLite mutations)
        briefs: list[tuple[int, str]] = []
        for n in batch:
            cur_st = load_state(task_ref)
            ph = next(p for p in cur_st["plan"]["phases"] if p["n"] == n)
            if ph["status"] == "waiting":
                await self._run_cli(["build", "phase", "start", str(n), task_ref.task_id], cwd=tree, env_extra=env)
            _c, out, _e = await self._run_cli(["build", "phase", "brief", str(n), task_ref.task_id, "--json"], cwd=tree, env_extra=env)
            bpath = Path(json.loads(out)["brief"])
            briefs.append((n, bpath.read_text(encoding="utf-8")))

        st_now = load_state(task_ref)

        async def _run_one_phase(phase_n: int, brief_text: str) -> tuple[int, RunResult]:
            _att, res = await self._run_agent_attempt(
                task_ref,
                st_now,
                stage="build",
                subkey=f"phase-{phase_n}",
                role="implementer",
                prompt=f"Execute Phase {phase_n} according to the brief below. Commit inside your territory and run the phase report command:\n\n{brief_text}",
                read_only=False,
                cancel_event=cancel,
            )
            return phase_n, res

        results = await asyncio.gather(*[_run_one_phase(n, b) for n, b in briefs])
        if cancel.is_set() or any(r.stopped for _n, r in results):
            return "stopped"

        for phase_n, res in results:
            if not res.ok:
                self._last_errors[task_ref.full_id] = f"phase {phase_n} failed: {res.error}"
                return "failed"
            cur_st = load_state(task_ref)
            ph = next(p for p in cur_st["plan"]["phases"] if p["n"] == phase_n)
            if not ph.get("report"):
                self._last_errors[task_ref.full_id] = f"phase {phase_n} finished without recording a phase report"
                return "failed"
            await self._run_cli(["build", "phase", "done", str(phase_n), task_ref.task_id], cwd=tree, env_extra=env)
        return "continue"

    async def _drive_review_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 6 (`review`): parallel checks + reviewer + verifier, plus bounded fix loop."""
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        cycle = st["review"]["cycles"][-1]
        cur_head = head_sha(tree)

        fix = _open_fix(cycle)
        if fix:
            if not fix.get("report"):
                _c, out, _e = await self._run_cli(["review", "fix", "brief", task_ref.task_id, "--json"], cwd=tree, env_extra=env)
                btext = Path(json.loads(out)["brief"]).read_text(encoding="utf-8")
                _att, res = await self._run_agent_attempt(
                    task_ref,
                    st,
                    stage="review",
                    subkey=f"fix-c{cycle['id']}-{fix['n']}",
                    role="implementer",
                    prompt=f"Fix all open items listed in this brief, commit, and run the fix report command:\n\n{btext}",
                    read_only=False,
                    cancel_event=cancel,
                )
                if res.stopped or cancel.is_set():
                    return "stopped"
                if not res.ok:
                    return "failed"
            await self._run_cli(["review", "fix", "done", task_ref.task_id], cwd=tree, env_extra=env)
            return "continue"

        all_chk, missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)
        exp_assign, exp_range = _review_assignment(st, cycle, cur_head)
        reviewed = any(r["assignment"] == exp_assign and r["range"] == exp_range for r in cycle.get("reviews", []))
        auto_cases = [c["n"] for c in st["plan"]["done_cases"] if not c["manual"]] if cycle["gate_level"] == "normal" else []
        rec_cases = {r["case"] for r in cycle.get("results", []) if r.get("head") == cur_head}
        missing_cases = [n for n in auto_cases if n not in rec_cases]

        jobs: list[asyncio.Future[Any] | Any] = []
        for cmd_str in missing_chk:
            jobs.append(self._run_shell_check(task_ref, st, cycle_id=cycle["id"], cmd_str=cmd_str, cur_head=cur_head, cancel_event=cancel))

        if not reviewed:
            _c, out, _e = await self._run_cli(["review", "brief", task_ref.task_id, "--json"], cwd=tree, env_extra=env)
            r_meta = json.loads(out)
            r_text = Path(r_meta["brief"]).read_text(encoding="utf-8")
            is_initial = r_meta.get("tier") == "primary"

            async def _do_review() -> RunResult:
                _att, res = await self._run_agent_attempt(
                    task_ref,
                    st,
                    stage="review",
                    subkey=f"review-{exp_assign}",
                    role="reviewer",
                    prompt=f"Review the diff per this brief. Record any findings and run `runweld review complete`:\n\n{r_text}",
                    read_only=True,
                    cycle_id=cycle["id"],
                    is_initial_review=is_initial,
                    cancel_event=cancel,
                )
                return res

            jobs.append(_do_review())

        if missing_cases:
            _c, out, _e = await self._run_cli(["review", "verify", "brief", task_ref.task_id, "--json"], cwd=tree, env_extra=env)
            v_text = Path(json.loads(out)["brief"]).read_text(encoding="utf-8")

            async def _do_verify() -> RunResult:
                _att, res = await self._run_agent_attempt(
                    task_ref,
                    st,
                    stage="review",
                    subkey=f"verify-c{cycle['id']}",
                    role="verifier",
                    prompt=f"Run end-to-end verification for the Done cases in this brief and record each result:\n\n{v_text}",
                    read_only=False,
                    cycle_id=cycle["id"],
                    cancel_event=cancel,
                )
                return res

            jobs.append(_do_verify())

        if jobs:
            outcomes = await asyncio.gather(*jobs)
            if cancel.is_set():
                return "stopped"
            for o in outcomes:
                if isinstance(o, RunResult):
                    if o.stopped:
                        return "stopped"
                    if not o.ok:
                        self._last_errors[task_ref.full_id] = o.error or "review/verify runner failed"
                        return "failed"
            return "continue"

        # All checks, review, and verify cases satisfied at cur_head
        open_items = open_defects_and_failures(st, cycle, cur_head)
        if open_items and len(cycle["fixes"]) < MAX_FIXES_PER_CYCLE:
            await self._run_cli(["review", "fix", "start", task_ref.task_id], cwd=tree, env_extra=env)
            return "continue"
        if failed_req:
            return "failed"

        pq = st["judge"].get("pending_question")
        if pq and not pq.get("answer"):
            return "waiting_human"

        # Run fresh primary judge directly from review -> judge
        return await self._drive_judge_step(task_ref, st, cancel)

    async def _drive_judge_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute Stage 7 (`judge` + hybrid `land`) and stop cleanly at `human-gate`."""
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        pq = st["judge"].get("pending_question")
        if pq and not pq.get("answer"):
            return "waiting_human"

        cycle = st["review"]["cycles"][-1]
        cur_head = head_sha(tree)
        verdicts = st["judge"].get("verdicts") or []
        last = verdicts[-1] if verdicts else None
        needs_verdict = not (last and last.get("cycle") == cycle["id"] and last.get("head") == cur_head)

        if needs_verdict:
            _c, out, _e = await self._run_cli(["judge", "brief", task_ref.task_id, "--json"], cwd=tree, env_extra=env)
            j_text = Path(json.loads(out)["brief"]).read_text(encoding="utf-8")
            _att, res = await self._run_agent_attempt(
                task_ref,
                st,
                stage="judge",
                subkey=f"judge-c{cycle['id']}",
                role="judge",
                prompt=f"Evaluate all evidence per this judge brief and record your verdict using the verdict command:\n\n{j_text}",
                read_only=True,
                cycle_id=cycle["id"],
                cancel_event=cancel,
            )
            if res.stopped or cancel.is_set():
                return "stopped"
            if not res.ok:
                self._last_errors[task_ref.full_id] = res.error or "judge runner failed"
                return "failed"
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
            await self._run_cli(["build", "round", "start", task_ref.task_id], cwd=tree, env_extra=env)
            return "continue"

        # pass or stopped -> land backup + verify -> human-gate
        backups = st["judge"]["land"]["backups"]
        has_backup = any(
            (b.get("verdict_head") or b.get("head")) == last["head"] and (b.get("cycle") in (None, last["cycle"]))
            for b in backups
        )
        if not has_backup:
            await self._run_cli(["judge", "land", "backup", task_ref.task_id], cwd=tree, env_extra=env)
        await self._run_cli(["judge", "land", "verify", task_ref.task_id], cwd=tree, env_extra=env)

        st_hg = load_state(task_ref)
        if st_hg["stage"] == "human-gate" and not st_hg["human_gate"].get("page"):
            guide = (
                f"# Review Guide — {st_hg['id']}\n\n"
                f"**Goal:** {st_hg['goal']}\n\n"
                f"**Branch:** `{st_hg['branch']}` (`{head_sha(tree)[:12]}`)\n\n"
                f"**Verdict:** {last.get('report', 'Passed verification.')}\n"
            )
            msg_args = []
            if (st_hg["run"].get("finish") or {}).get("how") != "ff-only":
                msg_args = ["--message", f"{st_hg['id']}: {st_hg['goal'][:72]}"]
            await self._run_cli(
                ["human-gate", "page", "write", task_ref.task_id, "--guide", guide, *msg_args],
                cwd=tree,
                env_extra=env,
            )
        return "waiting_human"

    async def drive_task(self, task_ref: TaskRef) -> dict[str, Any]:
        """Autonomously drive an approved task through build -> review -> judge until human-gate or stop."""
        uid = task_ref.full_id
        if self.is_running(uid):
            return {"ok": False, "outcome": "already_running", "task_uid": uid}
        cancel = asyncio.Event()
        self._cancels[uid] = cancel
        self._last_errors.pop(uid, None)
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
            self._running.pop(uid, None)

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
