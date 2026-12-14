"""Autonomous parallel async orchestrator for Runweld tasks (Spec/Plan drafting, Phase DAG, Review, Judge, Land)."""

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
    prior_cycle_review_notes,
    project_knowledge_lines,
)
from runweld.engine.machine import question_text, record_history
from runweld.engine.status import classify_task_status
from runweld.engine.structured import (
    StructuredValidationError,
    extract_json_object,
    format_output_schema,
    format_repair_prompt,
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
from runweld.factory.config import (
    load_project_knowledge,
    read_local_secrets,
)
from runweld.factory.models import TaskRef
from runweld.git_ops.verify import (
    changed_files_in_commit,
    changed_files_range,
    commit_is_after_base,
    dirty_paths,
    git,
    git_common_dir,
    head_sha,
    is_ancestor,
    norm_rel,
    path_inside_roots,
    paths_overlap,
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
    sha256_text,
    task_worktree_path,
)

AUTO_SPEC_PROMPT = (
    "Draft the specification (`spec.md`) based on the goal and discovery so far, "
    "or confirm if no lasting product rules change."
)
AUTO_PLAN_PROMPT = (
    "Draft the implementation plan (`plan.md`) and concise summary (`summary.md`) "
    "for the approved specification."
)

MAX_AUTO_GRANTS_PER_PHASE = 2
MAX_AUTO_GRANT_PATHS_PER_PHASE = 8


def _validate_auto_grant_paths(raw_paths: Any) -> list[str] | None:
    """Validate and normalize requested auto-grant paths; return None if empty or any path is unsafe."""
    if not isinstance(raw_paths, list) or not raw_paths:
        return None
    cleaned: list[str] = []
    for raw in raw_paths:
        if not isinstance(raw, str) or "\0" in raw or "\n" in raw or "\r" in raw:
            return None
        stripped = raw.strip()
        if not stripped:
            return None
        if stripped.startswith(("/", "\\")) or Path(stripped).is_absolute():
            return None
        rel_raw = stripped.replace("\\", "/")
        if rel_raw.startswith("/") or ".." in rel_raw.split("/"):
            return None
        rel = norm_rel(rel_raw)
        if not rel or rel == ".":
            return None
        parts = rel.split("/")
        if ".." in parts or ".git" in parts:
            return None
        if rel not in cleaned:
            cleaned.append(rel)
    return cleaned or None


def _is_test_only_path(path: str) -> bool:
    """Return True if a repo-relative path is a test or markdown documentation file."""
    rel = norm_rel(path).lower()
    if not rel:
        return False
    parts = rel.split("/")
    if any(seg in ("tests", "__tests__", "test") for seg in parts[:-1]):
        return True
    name = parts[-1]
    if name.endswith(".md"):
        return True
    if ".test." in name or ".spec." in name:
        return True
    if name.endswith("_test.py") or (name.startswith("test_") and name.endswith(".py")):
        return True
    return False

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


def _format_bucket_lines(title: str, bucket: dict[str, Any], *, include_bug_fields: bool = False) -> list[str]:
    status = str(bucket.get("status") or "pending")
    result = (bucket.get("result") or "").strip()
    reason = (bucket.get("reason") or "").strip()
    command = (bucket.get("command") or "").strip() if include_bug_fields else ""
    artifact = (bucket.get("artifact") or "").strip()
    qa = [item for item in (bucket.get("qa") or []) if isinstance(item, dict) and (item.get("question") or item.get("answer"))]
    open_qs = [q for q in (bucket.get("questions") or []) if isinstance(q, (str, dict)) and question_text(q).strip()]
    approved_by = (bucket.get("approved_by") or "").strip()
    approved_words = (bucket.get("approved_words") or "").strip()
    skipped_by = (bucket.get("skipped_by") or "").strip()
    skipped_words = (bucket.get("skipped_words") or "").strip()

    lines: list[str] = [f"## {title} ({status})"]
    if result:
        lines.append(f"- **Settled result:** {result}")
    if reason and status == "skipped":
        lines.append(f"- **Skip reason:** {reason}")
    if command:
        lines.append(f"- **Repro command:** `{command}`")
    if artifact:
        lines.append(f"- **Artifact:** `{artifact}`")
    if approved_by:
        lines.append(f"- **Confirmed by:** {approved_by}" + (f' ("{approved_words}")' if approved_words else ""))
    elif skipped_by:
        lines.append(f"- **Skipped by:** {skipped_by}" + (f' ("{skipped_words}")' if skipped_words else ""))
    if qa:
        lines.append("- **Recorded Q&A:**")
        for item in qa:
            q_txt = str(item.get("question") or "").strip()
            a_txt = str(item.get("answer") or "").strip()
            ctx_txt = str(item.get("context") or "").strip()
            opts = [str(o).strip() for o in (item.get("options") or []) if isinstance(o, str) and o.strip()]
            lines.append(f"  - Q: {q_txt}")
            if ctx_txt:
                lines.append(f"    Context: {ctx_txt}")
            if opts:
                lines.append(f"    Options: {' | '.join(opts)}")
            if a_txt:
                lines.append(f"    A: {a_txt}")
    if open_qs:
        lines.append("- **Open questions:**")
        for q_item in open_qs:
            q_txt = question_text(q_item).strip()
            lines.append(f"  - {q_txt}")
            if isinstance(q_item, dict):
                ctx_txt = str(q_item.get("context") or "").strip()
                opts = [str(o).strip() for o in (q_item.get("options") or []) if isinstance(o, str) and o.strip()]
                if ctx_txt:
                    lines.append(f"    Context: {ctx_txt}")
                if opts:
                    lines.append(f"    Options: {' | '.join(opts)}")
    return lines


def _format_durable_discovery_context(st: dict[str, Any]) -> str:
    """Format durable discovery Q&A/results, decisions, and notes from `state.json` for spec/plan prompts."""
    sections: list[str] = []
    discovery = st.get("discovery") or {}
    if st.get("bug"):
        bug = discovery.get("bug") or {}
        if bug.get("status") != "pending" or bug.get("result") or bug.get("qa") or bug.get("questions") or bug.get("command") or bug.get("artifact"):
            sections.append("\n".join(_format_bucket_lines("Bug Reproduction", bug, include_bug_fields=True)))
    else:
        clarify = discovery.get("clarify") or {}
        if clarify.get("status") != "pending" or clarify.get("result") or clarify.get("qa") or clarify.get("questions") or clarify.get("reason"):
            sections.append("\n".join(_format_bucket_lines("Clarify", clarify)))

    proto = discovery.get("prototype") or {}
    if proto.get("status") not in ("pending", "not-applicable") or proto.get("result") or proto.get("qa") or proto.get("questions") or proto.get("artifact") or proto.get("reason"):
        sections.append("\n".join(_format_bucket_lines("Prototype", proto)))

    decisions = [d for d in (st.get("decisions") or []) if isinstance(d, dict)]
    if decisions:
        d_lines = ["## Decisions"]
        for d in decisions:
            did = d.get("id") or "-"
            by = d.get("by") or "agent"
            phase_tag = f" P{d['phase']}" if d.get("phase") is not None else ""
            words_txt = (d.get("words") or "").strip()
            words_tag = f' [human: "{words_txt}"]' if words_txt else ""
            d_lines.append(f"- `{did}` ({by}{phase_tag}): {d.get('question', '')} -> {d.get('answer', '')}{words_tag}")
            ctx_txt = (d.get("context") or "").strip()
            if ctx_txt:
                d_lines.append(f"  - context: {ctx_txt}")
            why = (d.get("why") or "").strip()
            cost = (d.get("cost") or "").strip()
            if why or cost:
                d_lines.append(f"  - why: {why or '-'}; cost: {cost or '-'}")
        sections.append("\n".join(d_lines))

    notes = [n for n in (st.get("notes") or []) if isinstance(n, dict)]
    if notes:
        n_lines = ["## Human Notes"]
        for n in notes:
            num = n.get("n") or "?"
            status = n.get("status") or "open"
            cause = n.get("cause") or ""
            author = n.get("author") or "human"
            src = f" source={n['source']}" if n.get("source") else ""
            n_lines.append(f"- Note #{num} [{status}/{cause}] ({author}{src}): {n.get('text', '')}")
        sections.append("\n".join(n_lines))

    if not sections:
        return ""
    return "## Durable task context (from state.json)\n\n" + "\n\n".join(sections)


def render_durable_handoff_markdown(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    extra_summary: str | None = None,
) -> tuple[str, str]:
    """Deterministically build `<task>/handoff.md` and a concise summary directly from durable `state.json`."""
    stage = str(st.get("stage") or "clarify")
    goal = str(st.get("goal") or "").strip()
    tdir = task_ref.task_dir
    discovery = st.get("discovery") or {}
    clarify = discovery.get("clarify") or {}
    bug = discovery.get("bug") or {}
    proto = discovery.get("prototype") or {}
    sp = st.get("spec") or {}
    pl = st.get("plan") or {}

    blocks: list[str] = [
        "\n".join(
            [
                f"# Handoff — {task_ref.task_id} ({task_ref.project.key})",
                "",
                f"- **Goal:** {goal}",
                f"- **Stage:** `{stage}` (status: `{st.get('status') or 'active'}`, type: `{'bug' if st.get('bug') else 'feature'}`)",
                f"- **Branch:** `{st.get('branch') or ''}` (base `{(st.get('base') or '')[:12]}`)",
                f"- **Worktree:** `{task_worktree_path(task_ref, st)}`",
            ]
        )
    ]

    clean_extra = (extra_summary or "").strip()
    if clean_extra:
        blocks.append(f"## Summary\n\n{clean_extra}")

    if st.get("bug"):
        blocks.append("\n".join(_format_bucket_lines("Bug Reproduction", bug, include_bug_fields=True)))
    else:
        blocks.append("\n".join(_format_bucket_lines("Clarify", clarify)))

    if (
        proto.get("status") not in ("pending", "not-applicable")
        or proto.get("result")
        or proto.get("artifact")
        or proto.get("qa")
        or proto.get("questions")
        or proto.get("reason")
    ):
        blocks.append("\n".join(_format_bucket_lines("Prototype", proto)))

    decisions = [d for d in (st.get("decisions") or []) if isinstance(d, dict)]
    if decisions:
        d_lines = ["## Decisions"]
        for d in decisions:
            did = d.get("id") or "-"
            by = d.get("by") or "agent"
            phase_tag = f" P{d['phase']}" if d.get("phase") is not None else ""
            words_txt = (d.get("words") or "").strip()
            words_tag = f' [human: "{words_txt}"]' if words_txt else ""
            d_lines.append(f"- `{did}` ({by}{phase_tag}): {d.get('question', '')} -> {d.get('answer', '')}{words_tag}")
            ctx_txt = (d.get("context") or "").strip()
            if ctx_txt:
                d_lines.append(f"  - context: {ctx_txt}")
            why = (d.get("why") or "").strip()
            cost = (d.get("cost") or "").strip()
            if why or cost:
                d_lines.append(f"  - why: {why or '-'}; cost: {cost or '-'}")
        blocks.append("\n".join(d_lines))

    notes = [n for n in (st.get("notes") or []) if isinstance(n, dict)]
    if notes:
        n_lines = ["## Human Notes"]
        for n in notes:
            num = n.get("n") or "?"
            status = n.get("status") or "open"
            cause = n.get("cause") or ""
            author = n.get("author") or "human"
            src = f" source={n['source']}" if n.get("source") else ""
            n_lines.append(f"- Note #{num} [{status}/{cause}] ({author}{src}): {n.get('text', '')}")
        blocks.append("\n".join(n_lines))

    sp_lines = ["## Spec & Plan Status"]
    spec_desc = f"status=`{sp.get('status') or 'pending'}`"
    if sp.get("none"):
        spec_desc += f", none ({sp.get('none_reason') or 'no product rules change'})"
    if (tdir / "spec.md").is_file():
        spec_desc += ", `spec.md` present"
    if isinstance(sp.get("approved"), dict) and sp["approved"].get("by"):
        spec_desc += f", approved by {sp['approved']['by']}"
    sp_lines.append(f"- **Spec:** {spec_desc}")

    plan_desc = f"status=`{pl.get('status') or 'pending'}`"
    if pl.get("title"):
        plan_desc += f", title={pl['title']!r}"
    if pl.get("gate_level"):
        plan_desc += f", gate=`{pl['gate_level']}`"
    if (tdir / "plan.md").is_file():
        plan_desc += ", `plan.md` present"
    if (tdir / "summary.md").is_file():
        plan_desc += ", `summary.md` present"
    phases = pl.get("phases") or []
    if phases:
        done_cnt = sum(1 for ph in phases if ph.get("status") == "done")
        plan_desc += f", phases={done_cnt}/{len(phases)} done"
    sp_lines.append(f"- **Plan:** {plan_desc}")
    for ph in phases:
        sp_lines.append(f"  - P{ph.get('n', '?')} [{ph.get('status', 'waiting')}]: {ph.get('title', '')}")
    blocks.append("\n".join(sp_lines))

    summary = clean_extra
    if not summary:
        if stage == "clarify":
            summary = ((bug.get("result") if st.get("bug") else clarify.get("result")) or "").strip()
        elif stage == "prototype":
            summary = (proto.get("result") or "").strip()
        elif stage == "spec" and sp.get("none"):
            summary = (sp.get("none_reason") or "No lasting product rules change").strip()
    if not summary:
        settled = (
            (proto.get("result") or "").strip()
            or ((bug.get("result") if st.get("bug") else clarify.get("result")) or "").strip()
        )
        if settled:
            summary = settled[:180]
        else:
            summary = f"Handoff from {stage}: {goal[:140]}" if goal else f"Handoff from {stage}"

    markdown = "\n\n".join(blocks).rstrip() + "\n"
    return markdown, summary[:240]


def write_durable_handoff(
    task_ref: TaskRef,
    *,
    custom_markdown: str | None = None,
    extra_summary: str | None = None,
    to_stage: str | None = None,
    reason: str = "manual",
) -> dict[str, Any]:
    """Atomically write `<task>/handoff.md` and record durable handoff metadata in SQLite state."""
    st = load_state(task_ref)
    stage = str(st.get("stage") or "clarify")
    target_stage = to_stage or stage

    if custom_markdown is not None:
        md_text = custom_markdown.rstrip() + "\n"
        summary = (extra_summary or "").strip()
        if not summary:
            for raw_line in custom_markdown.splitlines():
                cleaned = raw_line.strip().lstrip("#").lstrip("-*").strip()
                if cleaned:
                    summary = cleaned[:240]
                    break
        if not summary:
            summary = f"Handoff from {stage}"
    else:
        md_text, summary = render_durable_handoff_markdown(task_ref, st, extra_summary=extra_summary)

    handoff_path = task_ref.task_dir / "handoff.md"
    atomic_write_text(handoff_path, md_text)

    with mutate_state(task_ref) as mst:
        prev_ho = int((mst.get("handoff") or {}).get("count") or 0)
        prev_ps = int((mst.get("planner_session") or {}).get("handoff_count") or 0)
        count = max(prev_ho, prev_ps) + 1
        mst["handoff"] = {
            "count": count,
            "at": utc_now(),
            "from_stage": stage,
            "summary": summary,
        }
        cur_ps = TaskOrchestrator._planner_session(mst)
        cur_ps["stage"] = target_stage
        cur_ps["session_id"] = ""
        cur_ps["handoff_count"] = count
        mst["planner_session"] = cur_ps
        detail = f"{stage} -> {target_stage}" if target_stage != stage else stage
        record_history(mst, "handoff", f"{detail} ({reason}): {summary[:100]}")

    return {
        "ok": True,
        "task_uid": task_ref.full_id,
        "task_id": task_ref.task_id,
        "from_stage": stage,
        "to_stage": target_stage,
        "handoff_count": count,
        "path": str(handoff_path),
        "summary": summary,
    }


synthesize_deterministic_handoff = write_durable_handoff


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
        self._phase_auto_grants: dict[tuple[str, int], int] = {}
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

    def recover(self, task_pk: int | None = None) -> int:
        return db.mark_running_attempts_stopped(task_pk, reason="previous run exited", check_alive=True)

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
            **{str(k): str(v) for k, v in local_env.items() if str(v) != ""},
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
                "install the CLI or update executors via `runweld profile add|use` or `factory.toml`/`project.toml`",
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
            if not grant_round:
                return cur
            with mutate_state(task_ref) as mst:
                judge = mst.setdefault("judge", {})
                judge["auto_rounds_extra"] = int(judge.get("auto_rounds_extra") or 0) + 1
                mst["build_blocker"] = None
                record_history(mst, "build.unblocked", "human granted extra auto-round")
            return None
        if clear_blocker:
            with mutate_state(task_ref) as mst:
                mst["build_blocker"] = None
                record_history(mst, "build.unblocked", "blocker cleared by human")
            return None
        return cur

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

    async def _draft_stage_turn(
        self,
        task_ref: TaskRef,
        user_text: str,
        *,
        stage: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Run an engine-driven drafting & validation turn for `spec` or `plan` ONLY."""
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError(
                "task-closed",
                f"task `{task_ref.task_id}` is `{st['status']}` and cannot draft stages",
            )
        cur_stage = stage or st["stage"]
        if cur_stage not in ("spec", "plan"):
            raise RunweldError(
                "invalid-draft-stage",
                f"engine stage drafting only supports `spec` and `plan`, got `{cur_stage}`",
                "run discovery (`clarify` / `prototype`) via `/runweld` in your native agent",
            )

        tree = task_worktree_path(task_ref, st)
        cwd = tree if tree.is_dir() else task_ref.project.checkout
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        env = self._runner_env(task_ref, st)
        uid = task_ref.full_id

        def _fail_turn(err_text: str, *, attempt_obj: dict[str, Any] | None = None, stopped: bool = False) -> dict[str, Any]:
            self._emit("task.updated", {"task_uid": uid, "task_id": tid})
            return {
                "ok": False,
                "stage": cur_stage,
                "reply": "",
                "ready_for_approval": False,
                "stage_action": None,
                "questions": [],
                "revision": None,
                "attempt": attempt_obj,
                "error": err_text,
                "stopped": stopped,
            }

        try:
            if cur_stage == "spec" and st["spec"]["status"] == "pending":
                await self._run_cli(["spec", "start", tid], cwd=cwd, env_extra=env)
                st = load_state(task_ref)
            elif cur_stage == "plan" and st["plan"]["status"] == "pending":
                await self._run_cli(["plan", "start", tid], cwd=cwd, env_extra=env)
                st = load_state(task_ref)

            handoff_parts: list[str] = []
            handoff_text = self._read_handoff_text(tdir)
            if handoff_text:
                handoff_parts.append(f"## Handoff from previous context\n\n{handoff_text}")
            durable_ctx = _format_durable_discovery_context(st)
            if durable_ctx:
                handoff_parts.append(durable_ctx)
            handoff_block = "\n\n".join(handoff_parts)

            kn = load_project_knowledge(task_ref.project)
            try:
                stage_guide = load_stage_guide(cur_stage)
            except RunweldError:
                stage_guide = ""

            prompt = render_prompt(
                "planner",
                task_id=tid,
                project=task_ref.project.key,
                goal=st["goal"],
                stage=cur_stage,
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
                conversation_history="",
                user_message=user_text.strip(),
                output_instructions=format_output_schema("planner_turn", stage=cur_stage, is_bug=bool(st["bug"])),
            )

            async def _post_check(parsed: dict[str, Any]) -> list[str]:
                errs: list[str] = []
                if parsed.get("artifact"):
                    resolved = self._resolve_optional_artifact(task_ref, tree, parsed["artifact"])
                    if resolved is None:
                        errs.append(f"artifact file `{parsed['artifact']}` does not exist on disk; create it or fix the path")
                    else:
                        parsed["artifact"] = resolved

                if cur_stage == "spec":
                    spec_path = tdir / "spec.md"
                    if not parsed.get("no_spec_changes") and spec_path.is_file():
                        spec_txt = spec_path.read_text(encoding="utf-8", errors="replace")
                        is_placeholder = "<!-- Write `none` if no product rules change" in spec_txt
                        if parsed["stage_action"] == "ready" or not is_placeholder:
                            code, out, err = await self._run_cli(["spec", "check", tid], cwd=cwd, env_extra=env, check=False)
                            if code != 0:
                                detail = (err or out).strip()
                                errs.append(f"runweld spec check failed — fix `{spec_path}`:\n{detail}")
                elif cur_stage == "plan":
                    plan_path = tdir / "plan.md"
                    if plan_path.is_file():
                        plan_txt = plan_path.read_text(encoding="utf-8", errors="replace")
                        is_placeholder = "<!-- " in plan_txt and "Territory: src/example/" in plan_txt
                        if parsed["stage_action"] == "ready" or not is_placeholder:
                            code, out, err = await self._run_cli(["plan", "compile", tid], cwd=cwd, env_extra=env, check=False)
                            if code != 0:
                                detail = (err or out).strip()
                                errs.append(f"runweld plan compile failed — fix `{plan_path}`:\n{detail}")
                    if parsed["stage_action"] == "ready" and not (tdir / "summary.md").is_file():
                        errs.append(f"stage_action is 'ready' but `{tdir / 'summary.md'}` does not exist — write <=350 words to `{tdir / 'summary.md'}`")
                return errs

            attempt, res, parsed = await self._run_structured_attempt(
                task_ref,
                st,
                stage=cur_stage,
                subkey=f"draft-{cur_stage}",
                role="planner",
                schema_kind="planner_turn",
                prompt=prompt,
                validator=lambda d, r: validate_planner_turn(d, stage=cur_stage, is_bug=bool(st["bug"]), raw_text=r),
                post_check=_post_check,
                read_only=False,
                resume_session=None,
                cancel_event=cancel_event,
            )

            if res.stopped or (cancel_event is not None and cancel_event.is_set()):
                return _fail_turn("Stopped", attempt_obj=attempt, stopped=True)

            if not res.ok or parsed is None:
                err_text = res.error or "planner runner failed"
                return _fail_turn(err_text, attempt_obj=attempt)

            if cur_stage == "spec" and parsed.get("no_spec_changes"):
                with mutate_state(task_ref) as mst:
                    mst["spec"]["none"] = True
                    if parsed.get("settled"):
                        mst["spec"]["none_reason"] = parsed["settled"]
                spec_path = tdir / "spec.md"
                spec_txt = spec_path.read_text(encoding="utf-8", errors="replace") if spec_path.is_file() else ""
                if not spec_txt or "<!-- Write `none` if no product rules change" in spec_txt:
                    reason_txt = (parsed.get("settled") or "No lasting product rules change.").strip()
                    atomic_write_text(spec_path, f"# {st['goal']}\n\n## Why\n{reason_txt}\n\n## Spec\nnone\n")
                await self._run_cli(["spec", "check", tid], cwd=cwd, env_extra=env, check=False)

            st_after = load_state(task_ref)
            ready_for_approval = False
            revision: str | None = None
            if cur_stage == "spec":
                ready_for_approval = bool(st_after["spec"].get("checked_digest") or st_after["spec"].get("none"))
            elif cur_stage == "plan":
                if st_after["plan"].get("compiled_digest") and (tdir / "summary.md").is_file():
                    code, out, _err = await self._run_cli(["plan", "review", tid, "--json"], cwd=cwd, env_extra=env, check=False)
                    if code == 0 and out.strip():
                        revision = json.loads(out).get("revision")
                        ready_for_approval = True

            self._emit("task.updated", {"task_uid": uid, "task_id": tid})
            return {
                "ok": True,
                "stage": cur_stage,
                "reply": parsed["reply"],
                "ready_for_approval": ready_for_approval,
                "stage_action": parsed["stage_action"],
                "questions": parsed["questions"],
                "revision": revision,
                "attempt": attempt,
                "error": None,
            }
        except RunweldError as exc:
            detail = f"{exc.message}\n\nFix: {exc.fix}" if exc.fix else exc.message
            return _fail_turn(detail)
        except Exception as exc:
            return _fail_turn(str(exc) or exc.__class__.__name__)
        finally:
            self._emit("task.updated", {"task_uid": uid, "task_id": tid})

    async def generate_handoff(
        self,
        task_ref: TaskRef,
        *,
        to_stage: str | None = None,
        reason: str = "manual",
        custom_markdown: str | None = None,
        extra_summary: str | None = None,
    ) -> dict[str, Any]:
        """Deterministically write `<task>/handoff.md` from durable task state (zero LLM call)."""
        payload = write_durable_handoff(
            task_ref,
            custom_markdown=custom_markdown,
            extra_summary=extra_summary,
            to_stage=to_stage,
            reason=reason,
        )
        payload_with_err = {**payload, "error": None}
        self._emit("task.handoff", payload_with_err)
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": task_ref.task_id})
        return payload_with_err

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
        """Stage-aware human approval with deterministic handoff between discovery/spec/plan stages."""
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError("task-closed", f"task `{task_ref.task_id}` is `{st['status']}`")
        stage = st["stage"]
        tid = task_ref.task_id
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        handoff_res: dict[str, Any] | None = None
        run_res: dict[str, Any] | None = None

        if stage == "clarify":
            next_stage = "spec" if st["discovery"]["prototype"]["status"] == "skipped" else "prototype"
            if st["bug"]:
                if st["discovery"]["bug"]["status"] == "pending":
                    await self._run_cli(["clarify", "bug", "start", tid], cwd=tree, env_extra=env)
                    st = load_state(task_ref)
                cmd = repro_command or st["discovery"]["bug"].get("command")
                art = artifact or st["discovery"]["bug"].get("artifact")
                if not cmd or not art:
                    raise RunweldError(
                        "missing-bug-evidence",
                        "bug clarify approval requires both reproduction command (`--command`) and red-test artifact (`--artifact`)",
                    )
                if do_handoff:
                    handoff_res = await self.generate_handoff(task_ref, to_stage=next_stage, reason="stage-transition")
                    if not handoff_res["ok"]:
                        raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
                res_txt = reason or st["discovery"]["bug"].get("result") or (handoff_res["summary"] if handoff_res else None) or words
                _c, out, _e = await self._run_cli(
                    [
                        "clarify",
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
                if st["discovery"]["clarify"]["status"] == "pending":
                    await self._run_cli(["clarify", "start", tid], cwd=tree, env_extra=env)
                    st = load_state(task_ref)
                if do_handoff:
                    handoff_res = await self.generate_handoff(task_ref, to_stage=next_stage, reason="stage-transition")
                    if not handoff_res["ok"]:
                        raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
                res_txt = reason or st["discovery"]["clarify"].get("result") or (handoff_res["summary"] if handoff_res else None) or words
                _c, out, _e = await self._run_cli(
                    ["clarify", "done", tid, "--result", res_txt, "--by", by, "--words", words, "--json"],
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
            res_txt = reason or st["discovery"]["prototype"].get("result") or (handoff_res["summary"] if handoff_res else None) or words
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

        after_st = load_state(task_ref)
        if auto_run and after_st["status"] == "active" and after_st["stage"] in ("spec", "plan", "build", "review", "judge"):
            run_res = await self.drive_task(task_ref)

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
        auto_run: bool = False,
    ) -> dict[str, Any]:
        """Skip an optional discovery stage (`clarify` feature or `prototype`) with explicit human attribution."""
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

        if stage == "clarify":
            if st["bug"]:
                raise RunweldError("cannot-skip-bug", "bug tasks cannot skip `clarify bug`")
            _c, out, _e = await self._run_cli(
                ["clarify", "skip", tid, "--by", clean_by, "--words", clean_words, "--reason", clean_reason, "--json"],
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
                "only optional feature `clarify` and `prototype` stages can be skipped",
            )

        cli_res = json.loads(out) if out.strip() else {}
        after_st = load_state(task_ref)
        with mutate_state(task_ref) as mst:
            cur_ps = self._planner_session(mst)
            cur_ps["stage"] = after_st["stage"]
            cur_ps["session_id"] = ""
            mst["planner_session"] = cur_ps

        run_res: dict[str, Any] | None = None
        if auto_run and after_st["status"] == "active" and after_st["stage"] in ("spec", "plan", "build", "review", "judge"):
            run_res = await self.drive_task(task_ref)

        final_st = load_state(task_ref)
        self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
        return {
            "ok": True if (run_res is None or run_res.get("ok")) else False,
            "skipped_stage": stage,
            "stage": final_st["stage"],
            "result": cli_res,
            "run": run_res,
        }

    async def answer_judge(
        self,
        task_ref: TaskRef,
        *,
        text: str,
        auto_run: bool = True,
    ) -> dict[str, Any]:
        """Record a human answer to a pending judge question and optionally resume the engine."""
        st = load_state(task_ref)
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        _c, out, _e = await self._run_cli(
            ["judge", "answer", task_ref.task_id, "--text", text, "--json"],
            cwd=tree,
            env_extra=env,
        )
        cli_res = json.loads(out) if out.strip() else {}
        run_res = await self.drive_task(task_ref) if auto_run else None
        final_st = load_state(task_ref)
        return {
            "ok": True if (run_res is None or run_res.get("ok")) else False,
            "stage": final_st["stage"],
            "result": cli_res,
            "run": run_res,
        }

    async def start_round(
        self,
        task_ref: TaskRef,
        *,
        auto_run: bool = True,
    ) -> dict[str, Any]:
        """Start a human-authorized feedback round and optionally drive it through review/judge/land."""
        st = load_state(task_ref)
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        _c, out, _e = await self._run_cli(
            ["build", "round", "start", task_ref.task_id, "--json"],
            cwd=tree,
            env_extra=env,
        )
        cli_res = json.loads(out) if out.strip() else {}
        run_res = await self.drive_task(task_ref) if auto_run else None
        final_st = load_state(task_ref)
        return {
            "ok": True if (run_res is None or run_res.get("ok")) else False,
            "stage": final_st["stage"],
            "result": cli_res,
            "run": run_res,
        }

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

        blocked_results: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
        blocked_item: tuple[int, dict[str, Any], dict[str, Any]] | None = None
        failed_error: str | None = None

        # Process completed phases first so their territories are released before evaluating parallel grant requests.
        for phase_n, att, res, parsed in results:
            if not res.ok or parsed is None:
                if not failed_error:
                    failed_error = f"phase {phase_n} failed: {res.error}"
                continue
            if parsed["status"] == "blocked":
                blocked_results.append((phase_n, att, parsed))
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

        for phase_n, att, parsed in blocked_results:
            auto_granted = False
            if parsed.get("reason") == "needs_grant" and parsed.get("paths"):
                req_paths = _validate_auto_grant_paths(parsed.get("paths"))
                if req_paths:
                    cur_st = load_state(task_ref)
                    ph = next((p for p in cur_st["plan"]["phases"] if p["n"] == phase_n), None)
                    if ph is not None and ph.get("status") == "in progress":
                        existing_grants = list(ph.get("grants") or [])
                        owned_roots = list(ph.get("territory") or []) + existing_grants
                        new_paths = [p for p in req_paths if not path_inside_roots(p, owned_roots)]
                        grant_key = (task_ref.full_id, phase_n)
                        turns_used = self._phase_auto_grants.get(grant_key, 0)
                        has_conflict = any(
                            paths_overlap(rp, root)
                            for other in cur_st["plan"]["phases"]
                            if other["n"] != phase_n and other.get("status") == "in progress"
                            for root in (list(other.get("territory") or []) + list(other.get("grants") or []))
                            for rp in new_paths
                        )
                        within_budget = (
                            bool(new_paths)
                            and turns_used < MAX_AUTO_GRANTS_PER_PHASE
                            and (len(existing_grants) + len(new_paths) <= MAX_AUTO_GRANT_PATHS_PER_PHASE)
                        )
                        if within_budget and not has_conflict:
                            try:
                                for rp in new_paths:
                                    await self._run_cli(["build", "grant", str(phase_n), rp, tid], cwd=tree, env_extra=env)
                                self._phase_auto_grants[grant_key] = turns_used + 1
                                paths_csv = ", ".join(new_paths)
                                reason_q = (
                                    str(parsed.get("question") or "").strip()
                                    or f"Phase {phase_n} requested territory grant for {paths_csv}"
                                )
                                partial_note = str(parsed.get("partial_became") or "").strip()
                                ctx_parts = [
                                    f"Phase {phase_n} (`{ph['title']}`) returned blocked (needs_grant) requesting: {paths_csv}."
                                ]
                                if partial_note:
                                    ctx_parts.append(f"Progress so far: {partial_note}")
                                ctx_parts.append(
                                    "Verified all requested paths are valid repo-relative paths with no overlap against other active phases."
                                )
                                await self._run_cli(
                                    [
                                        "build",
                                        "decision",
                                        tid,
                                        "--phase",
                                        str(phase_n),
                                        "--context",
                                        " ".join(ctx_parts),
                                        "--question",
                                        reason_q,
                                        "--from",
                                        paths_csv,
                                        "--answer",
                                        f"Auto-granted {paths_csv} to Phase {phase_n}",
                                        "--why",
                                        (
                                            f"Non-conflicting territory expansion within auto-grant budget "
                                            f"({turns_used + 1}/{MAX_AUTO_GRANTS_PER_PHASE} turns, "
                                            f"{len(existing_grants) + len(new_paths)}/{MAX_AUTO_GRANT_PATHS_PER_PHASE} paths)"
                                        ),
                                        "--cost",
                                        "Low — reversible before land; audited by Reviewer and Judge",
                                        "--by",
                                        "engine",
                                    ],
                                    cwd=tree,
                                    env_extra=env,
                                )
                                self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
                                auto_granted = True
                            except RunweldError:
                                auto_granted = False
            if not auto_granted and blocked_item is None:
                blocked_item = (phase_n, att, parsed)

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
        exp_assign, exp_range = _review_assignment(st, cycle, cur_head, tree=tree)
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
            r_kn_lines = ([kn_block] if kn_block else []) + prior_cycle_review_notes(st, cycle)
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
                knowledge_block="\n".join(r_kn_lines),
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
            verify_delta_note = ""
            if (
                cycle["id"] > 1
                and cycle["gate_level"] == "normal"
                and not (ev_owed and ev_owed.get("owed") == "verify")
            ):
                cycles = (st.get("review") or {}).get("cycles") or []
                prev_cycle = cycles[-2] if len(cycles) >= 2 else None
                prev_head = str((prev_cycle or {}).get("head") or "").strip()
                if prev_cycle is not None and prev_head and is_ancestor(tree, prev_head, cur_head):
                    prev_latest_res: dict[int, dict[str, Any]] = {}
                    for r in prev_cycle.get("results") or []:
                        if r.get("head") == prev_head:
                            prev_latest_res[r["case"]] = r
                    all_prev_passed = bool(auto_cases) and all(
                        prev_latest_res.get(c["n"], {}).get("outcome") == "passed" for c in auto_cases
                    )
                    try:
                        delta_files = changed_files_range(tree, prev_head, cur_head)
                    except RunweldError:
                        delta_files = []
                    if all_prev_passed and delta_files:
                        if all(_is_test_only_path(f) for f in delta_files):
                            resolved_caps: dict[int, str | None] = {}
                            for c_num in missing_cases:
                                raw_cap = (prev_latest_res.get(c_num) or {}).get("capture")
                                resolved_caps[c_num] = (
                                    self._resolve_optional_artifact(task_ref, tree, raw_cap)
                                    if isinstance(raw_cap, str) and raw_cap.strip()
                                    else None
                                )
                            if all(resolved_caps.values()):
                                for c_num in missing_cases:
                                    prev_rec = prev_latest_res[c_num]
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
                                        str(c_num),
                                        "--outcome",
                                        "passed",
                                        "--capture",
                                        str(resolved_caps[c_num]),
                                        "--detail",
                                        f"Carried forward from Cycle {prev_cycle['id']} (test/doc-only delta)",
                                    ]
                                    if prev_rec.get("width") is not None and str(prev_rec["width"]).isdigit():
                                        v_args.extend(["--width", str(prev_rec["width"])])
                                    await self._run_cli(v_args, cwd=tree, env_extra=env)
                                return "continue"
                        shown = delta_files[:20]
                        extra = f" (+{len(delta_files) - 20} more)" if len(delta_files) > 20 else ""
                        verify_delta_note = (
                            f"Cycle {prev_cycle['id']} already passed all Done cases on `{prev_head[:12]}`. "
                            f"Files changed since Cycle {prev_cycle['id']}: "
                            f"{', '.join(f'`{f}`' for f in shown)}{extra}. "
                            "Prioritize re-verifying cases affected by these changed files cleanly."
                        )

            artifacts_dir = tdir / "artifacts"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            v_ec = resolve_role_executor(st["run"], "verifier")
            v_brief_path = tdir / "briefs" / f"verify-cycle-{cycle['id']}.md"
            case_lines = [f"- Case #{c['n']}: {c['text']}" for c in missing_case_objs]
            rt_cfg = (st.get("run") or {}).get("runtime") or {}
            v_kn_lines = [kn_block] if kn_block else []
            if rt_cfg.get("dev"):
                v_kn_lines.append(f"- **Dev command:** `{rt_cfg['dev']}`")
            if rt_cfg.get("url"):
                v_kn_lines.append(f"- **App URL:** `{rt_cfg['url']}`")
            if rt_cfg.get("e2e"):
                v_kn_lines.append(f"- **E2E verification:** {rt_cfg['e2e']}")
            if verify_delta_note:
                v_kn_lines.append(f"- **Incremental verify note:** {verify_delta_note}")
            v_prompt = render_prompt(
                "verifier",
                task_id=tid,
                cycle_id=cycle["id"],
                executor=_fmt_exec(v_ec),
                worktree=str(tree),
                head=cur_head,
                artifacts_dir=str(artifacts_dir),
                knowledge_block="\n".join(v_kn_lines),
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
                            f"Resume with `runweld run {tid} --grant-round` to grant one more round, or override with "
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

    def _spec_ready_for_human(self, task_ref: TaskRef, st: dict[str, Any]) -> bool:
        sp = st.get("spec") or {}
        if sp.get("none") and sp.get("status") != "pending":
            return True
        spec_file = task_ref.task_dir / "spec.md"
        if not spec_file.is_file() or sp.get("status") == "pending":
            return False
        try:
            cur_digest = sha256_text(spec_file.read_text(encoding="utf-8"))
        except OSError:
            return False
        return bool(sp.get("checked_digest") and sp.get("checked_digest") == cur_digest)

    def _plan_ready_for_human(self, task_ref: TaskRef, st: dict[str, Any]) -> bool:
        pl = st.get("plan") or {}
        plan_file = task_ref.task_dir / "plan.md"
        summary_file = task_ref.task_dir / "summary.md"
        if pl.get("status") == "pending" or not plan_file.is_file() or not summary_file.is_file():
            return False
        try:
            cur_digest = sha256_text(plan_file.read_text(encoding="utf-8"))
        except OSError:
            return False
        return bool(pl.get("compiled_digest") and pl.get("compiled_digest") == cur_digest)

    async def drive_task(
        self,
        task_ref: TaskRef,
        *,
        cancel_event: asyncio.Event | None = None,
        grant_round: bool = False,
        clear_blocker: bool = False,
    ) -> dict[str, Any]:
        """Drive a task autonomously across the full lifecycle until the next human gate, stop, or completion.

        Handles:
        - `clarify` / `prototype` -> native-agent discovery (never spawns an LLM; immediately returns routed waiting_human)
        - `spec` (pending/unchecked) -> draft & check spec.md -> pause for human approval
        - `plan` (pending/uncompiled) -> draft & compile plan.md + summary.md -> pause for human approval
        - `build` -> `review` -> `judge` -> `land` -> pause at `human-gate` (or judge question / blocker)
        """
        uid = task_ref.full_id
        current = asyncio.current_task()
        existing = self._running.get(uid)
        if existing is not None and existing is not current and not existing.done():
            return {"ok": False, "outcome": "already_running", "task_uid": uid}

        # Recover stale attempts for this task before acquiring the execution lease.
        self.recover(task_ref.pk)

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
        cancel = cancel_event or asyncio.Event()
        self._cancels[uid] = cancel
        self._last_errors.pop(uid, None)
        self._emit("run.started", {"task_uid": uid, "task_id": task_ref.task_id})
        outcome = "waiting_human"
        error = ""
        last_turn: dict[str, Any] | None = None
        pending_grant = bool(grant_round)
        pending_clear = bool(clear_blocker)

        try:
            async with self._task_sem:
                while not cancel.is_set():
                    st = load_state(task_ref)
                    if st["status"] != "active":
                        outcome = st["status"]
                        break
                    stage = st["stage"]

                    if stage in ("clarify", "prototype"):
                        outcome = "waiting_human"
                        break

                    if stage == "spec":
                        if self._spec_ready_for_human(task_ref, st):
                            outcome = "waiting_human"
                            break
                        last_turn = await self._draft_stage_turn(task_ref, AUTO_SPEC_PROMPT, stage="spec", cancel_event=cancel)
                        if last_turn.get("stopped") or cancel.is_set():
                            outcome = "stopped"
                        elif not last_turn.get("ok"):
                            outcome = "failed"
                            error = str(last_turn.get("error") or "spec drafting failed")
                        else:
                            outcome = "waiting_human"
                        break

                    if stage == "plan":
                        if self._plan_ready_for_human(task_ref, st):
                            outcome = "waiting_human"
                            break
                        last_turn = await self._draft_stage_turn(task_ref, AUTO_PLAN_PROMPT, stage="plan", cancel_event=cancel)
                        if last_turn.get("stopped") or cancel.is_set():
                            outcome = "stopped"
                        elif not last_turn.get("ok"):
                            outcome = "failed"
                            error = str(last_turn.get("error") or "plan drafting failed")
                        else:
                            outcome = "waiting_human"
                        break

                    if stage in ("human-gate", "finish"):
                        outcome = "waiting_human"
                        break

                    if stage in ("build", "judge"):
                        blocker = self._resolve_blocker_before_run(
                            task_ref,
                            grant_round=pending_grant,
                            clear_blocker=pending_clear,
                        )
                        pending_grant = False
                        pending_clear = False
                        if blocker is not None:
                            outcome = "waiting_human"
                            break
                        st = load_state(task_ref)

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
                else:
                    outcome = "stopped"
        except asyncio.CancelledError:
            outcome = "stopped"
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
        from runweld.engine.next_router import _route_task

        try:
            routed = _route_task(task_ref, final_st)
        except (RunweldError, OSError, KeyError, UnicodeError):
            routed = {"actions": []}
        display = classify_task_status(task_ref, final_st, routed=routed, live_process=False)
        revision = last_turn.get("revision") if isinstance(last_turn, dict) else None
        if not revision and final_st["stage"] == "plan":
            from runweld.cli.commands.spec_plan import compute_live_plan_revision

            revision = compute_live_plan_revision(task_ref.task_dir, final_st)
        elif not revision and final_st["stage"] == "human-gate":
            page = (final_st.get("human_gate") or {}).get("page")
            if isinstance(page, dict):
                from runweld.cli.commands.judge_finish import compute_live_human_gate_page_revision

                revision, _drifted = compute_live_human_gate_page_revision(task_ref.task_dir, page)

        result: dict[str, Any] = {
            "ok": outcome in ("waiting_human", "merged", "completed"),
            "outcome": outcome,
            "state": display["state"],
            "reason": display["reason"],
            "checkpoint": display["checkpoint"],
            "next_action": display["next_action"],
            "actions": list(routed.get("actions") or []),
            "task_uid": uid,
            "task_id": task_ref.task_id,
            "stage": final_st["stage"],
            "status": final_st["status"],
            "error": error or None,
        }
        if revision:
            result["revision"] = revision
        if isinstance(last_turn, dict):
            if last_turn.get("reply"):
                result["reply"] = last_turn["reply"]
            if last_turn.get("questions"):
                result["questions"] = last_turn["questions"]
            result["ready_for_approval"] = bool(last_turn.get("ready_for_approval"))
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
