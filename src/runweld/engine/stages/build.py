"""Build stage (Stage 4) orchestration: rounds, parallel phase DAG, and auto-grants."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.phase_checks import assigned_phase_checks, phase_report_problems
from runweld.core.schema import resolve_role_executor
from runweld.core.skills import format_task_skills_block
from runweld.core.structured import (
    format_output_schema,
    validate_implementer_phase,
    validate_implementer_round,
)
from runweld.engine.handoff import _fmt_exec, _knowledge_block
from runweld.engine.results import apply_result
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.git_ops.verify import (
    changed_files_in_commit,
    commit_is_after_base,
    dirty_paths,
    git,
    head_sha,
    is_ancestor,
    norm_rel,
    path_inside_roots,
    paths_overlap,
)
from runweld.git_ops.worktree import cherry_pick_commits, remove_phase_worktree
from runweld.guides.loader import load_role_guide
from runweld.prompts import render_prompt
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.build import _open_round, render_round_brief, require_approved_phase_plan, unreported_phase_changes
from runweld.workflow.workspace import prepare_phase_worktree, run_supervised_task_setup, task_setup_lock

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


def _infer_commits(
    tree: Path,
    before_head: str,
    *,
    output_head: str = "HEAD",
) -> list[str]:
    """Return commits made between `before_head` and the output revision."""
    proc = git("rev-list", "--reverse", f"{before_head}..{output_head}", cwd=tree, check=False)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _existing_phase_worktree(task_ref: TaskRef, phase_n: int) -> tuple[Path, str] | None:
    """Return `(phase_tree, phase_branch)` if an unresolved isolated attempt exists for `phase_n`."""
    from runweld.engine.status import (
        acknowledged_failed_attempt_ids,
        acknowledged_legacy_attempt_ids,
        read_run_status_record,
    )
    from runweld.engine.supervisor import is_unstarted_dispatch

    subkey = f"phase-{phase_n}"
    status_record = read_run_status_record(task_ref)
    acknowledged = acknowledged_legacy_attempt_ids(status_record)
    acknowledged_failed = acknowledged_failed_attempt_ids(status_record)
    attempts = [
        item for item in db.list_attempts(task_ref.pk)
        if item["stage"] == "build" and item["role"] == "implementer"
        and (item["subkey"] == subkey or item["subkey"].startswith(f"{subkey}-repair-"))
        and not is_unstarted_dispatch(item)
        and not (item["id"] in acknowledged and item["status"] == "stopped" and not item["assignment_json"])
        and not (item["id"] in acknowledged_failed and item["status"] == "failed")
    ]
    resolved = max((item["id"] for item in attempts if item["applied_at"]), default=0)
    pending = [item for item in attempts if item["id"] > resolved]
    if not pending:
        return None
    raw = pending[-1].get("assignment_json") or ""
    if not raw:
        return None
    try:
        meta = json.loads(raw)
    except ValueError:
        return None
    if isinstance(meta, dict) and isinstance(meta.get("worktree"), str) and isinstance(meta.get("branch"), str):
        if meta["worktree"] and meta["branch"]:
            return Path(meta["worktree"]), meta["branch"]
    return None


def _can_clean_unused_phase_worktree(phase_tree: Path, before_head: str) -> bool:
    if not phase_tree.is_dir():
        return True
    try:
        return head_sha(phase_tree) == before_head and not dirty_paths(phase_tree)
    except RunweldError:
        return False


class BuildStageMixin:
    """Mixin for Stage 4 (`build`) orchestration."""

    async def _drive_build_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 4 (`build`) using pure IoC structured outputs."""
        require_approved_phase_plan(st)
        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        env = self._runner_env(task_ref, st)
        if not (st.get("alloc") or {}).get("setup_done"):
            with task_setup_lock(task_ref):
                st = load_state(task_ref)
                await run_supervised_task_setup(task_ref, st, cancel)
                with mutate_state(task_ref) as mst:
                    mst["alloc"] = st["alloc"]
                st = load_state(task_ref)
            env = self._runner_env(task_ref, st)

        kn = load_project_knowledge(task_ref.project)
        kn_block = _knowledge_block(kn)

        rnd = _open_round(st)
        if rnd:
            if not rnd.get("report"):
                ec = resolve_role_executor(st["run"], "implementer")
                human_note_ids = [
                    n["n"]
                    for n in st["notes"]
                    if n["n"] in rnd["notes"] and n["author"] == "human" and not n.get("source")
                ]
                brief_path = tdir / "briefs" / f"round-{rnd['n']}.md"
                prompt = render_round_brief(
                    task_ref, st, rnd,
                    executor=_fmt_exec(ec),
                    knowledge_block=kn_block,
                    output_instructions=format_output_schema("implementer_round", human_note_ids=human_note_ids),
                )
                atomic_write_text(brief_path, prompt)

                def _check_round_post(parsed: dict[str, Any], before_head: str, output_head: str) -> list[str]:
                    if parsed["status"] == "blocked":
                        return []
                    errs: list[str] = []
                    dirty = dirty_paths(tree)
                    if dirty:
                        errs.append(f"worktree has uncommitted changes ({', '.join(dirty[:5])}); commit or discard them")
                    if not parsed["commits"]:
                        parsed["commits"] = _infer_commits(tree, before_head, output_head=output_head)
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

                note_sources = parsed["note_sources"]
                commands = [
                    ["human-gate", "note", "edit", str(nid), tid, "--source", note_sources[str(nid)]]
                    for nid in human_note_ids if str(nid) in note_sources
                ]
                rep_args = ["build", "round", "report", tid, "--became", parsed["became"]]
                for sha in parsed.get("commits") or []:
                    rep_args.extend(["--commit", sha])
                apply_result(task_ref, attempt, [*commands, rep_args, ["build", "round", "done", tid]])
            else:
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
        ec = resolve_role_executor(st["run"], "implementer")
        role_guide = load_role_guide("implementer").strip()
        use_isolated_for_new = len(batch) >= 2 and st.get("workspace") == "worktree"

        # Start waiting phases, prepare isolated phase worktrees (when parallel in worktree mode),
        # and write IoC prompts sequentially before parallel dispatch.
        prepared: list[tuple[int, dict[str, Any], Path, str, Path, str, bool]] = []
        freshly_created: list[tuple[Path, str]] = []
        try:
            for n in batch:
                cur_st = load_state(task_ref)
                ph = next(p for p in cur_st["plan"]["phases"] if p["n"] == n)
                if ph["status"] == "waiting":
                    await self._run_cli(["build", "phase", "start", str(n), tid], cwd=tree, env_extra=env)
                    cur_st = load_state(task_ref)
                    ph = next(p for p in cur_st["plan"]["phases"] if p["n"] == n)

                existing_phase_wt = _existing_phase_worktree(task_ref, n)
                if existing_phase_wt is not None:
                    phase_tree, phase_branch = existing_phase_wt
                    is_isolated = True
                elif use_isolated_for_new:
                    pw = prepare_phase_worktree(task_ref, cur_st, n, reset_existing=True)
                    phase_tree = pw["worktree"]
                    phase_branch = pw["branch"]
                    is_isolated = True
                    freshly_created.append((phase_tree, phase_branch))
                else:
                    phase_tree = tree
                    phase_branch = cur_st["branch"]
                    is_isolated = False

                configured_phase_checks = assigned_phase_checks(cur_st["run"], n)
                phase_candidates = list((cur_st["run"].get("checks") or {}).get("phase") or [])
                if configured_phase_checks:
                    phase_checks_text = ", ".join(configured_phase_checks)
                elif phase_candidates:
                    phase_checks_text = f"choose local check(s) covering territory (candidates: {', '.join(phase_candidates)})"
                else:
                    phase_checks_text = "run relevant local check(s) covering your territory"
                brief_path = tdir / "briefs" / f"phase-{n}.md"
                prompt = render_prompt(
                    "implementer-phase",
                    task_id=tid,
                    phase_n=n,
                    phase_title=ph["title"],
                    executor=_fmt_exec(ec),
                    worktree=str(phase_tree),
                    branch=phase_branch,
                    territory=", ".join(ph["territory"]),
                    grants=", ".join(ph.get("grants") or []) or "none",
                    spec_file=str(tdir / "spec.md"),
                    plan_file=str(tdir / "plan.md"),
                    knowledge_block=kn_block,
                    skills_block=format_task_skills_block(cur_st["run"].get("skills") or [], role="implementer"),
                    phase_checks=phase_checks_text,
                    note_block="",
                    output_instructions=format_output_schema("implementer_phase", configured_checks=configured_phase_checks),
                    role_guide=role_guide,
                )
                atomic_write_text(brief_path, prompt)
                prepared.append((n, ph, brief_path, prompt, phase_tree, phase_branch, is_isolated))
        except BaseException:
            for wt_path, wt_branch in freshly_created:
                try:
                    remove_phase_worktree(
                        task_ref.project, phase_tree=wt_path, phase_branch=wt_branch, task_id=tid,
                    )
                except (OSError, RunweldError):
                    pass
            raise

        st_now = load_state(task_ref)

        async def _run_one_phase(
            phase_n: int,
            ph: dict[str, Any],
            brief_path: Path,
            prompt: str,
            phase_tree: Path,
            phase_branch: str,
            is_isolated: bool,
        ) -> tuple[int, dict[str, Any], RunResult, dict[str, Any] | None, Path, str, bool]:
            allowed_roots = list(ph["territory"]) + list(ph.get("grants") or [])
            configured_phase_checks = assigned_phase_checks(st_now["run"], phase_n)

            def _check_phase_post(parsed: dict[str, Any], before_head: str, output_head: str) -> list[str]:
                if parsed["status"] == "blocked":
                    return []
                errs = phase_report_problems(
                    phase_n,
                    configured_phase_checks,
                    parsed["checks"],
                    root=phase_tree,
                    phases=st_now["plan"]["phases"],
                    phase=ph,
                )
                if is_isolated:
                    dirty = dirty_paths(phase_tree)
                    if dirty:
                        errs.append(
                            f"uncommitted files remain in Phase {phase_n} worktree ({', '.join(dirty[:5])}); "
                            "commit or discard all uncommitted changes"
                        )
                else:
                    dirty = [p for p in dirty_paths(phase_tree) if path_inside_roots(p, allowed_roots)]
                    if dirty:
                        errs.append(
                            f"uncommitted files remain in Phase {phase_n} territory ({', '.join(dirty[:5])}); "
                            "commit or discard changes inside your territory"
                        )
                commits = list(parsed.get("commits") or [])
                if is_isolated:
                    inferred = _infer_commits(phase_tree, before_head, output_head=output_head)
                    unreported = {
                        sha: changed_files_in_commit(phase_tree, sha)
                        for sha in inferred
                        if sha not in commits
                    }
                    parsed["commits"] = [*commits, *unreported]
                    min_base = before_head
                else:
                    unreported = unreported_phase_changes(phase_tree, st_now, ph, before_head, output_head, commits)
                    parsed["commits"] = [*commits, *unreported]
                    min_base = st_now["base"]
                if not commits and not unreported:
                    errs.append(
                        f"no commits found for Phase {phase_n} on branch `{phase_branch}` after {min_base[:12]} "
                        "inside your territory; commit your changes and include the commit SHA(s) in `commits`"
                    )
                    return errs
                for sha in parsed["commits"]:
                    try:
                        if not commit_is_after_base(phase_tree, min_base, sha) or not is_ancestor(phase_tree, sha, output_head):
                            errs.append(f"commit {sha} is not on branch `{phase_branch}` after base {min_base[:12]}")
                            continue
                        paths = unreported[sha] if sha in unreported else changed_files_in_commit(phase_tree, sha)
                        for changed in paths:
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
                validator=lambda d, r: validate_implementer_phase(d, configured_checks=None, raw_text=r),
                post_check=_check_phase_post,
                configured_checks=configured_phase_checks,
                read_only=False,
                cancel_event=cancel,
                worktree_override=phase_tree if is_isolated else None,
                branch_override=phase_branch if is_isolated else None,
            )
            return phase_n, att, res, parsed, phase_tree, phase_branch, is_isolated

        outcomes = await asyncio.gather(
            *[_run_one_phase(n, ph, bp, pr, ptree, pbr, iso) for n, ph, bp, pr, ptree, pbr, iso in prepared],
            return_exceptions=True,
        )
        if any(isinstance(item, asyncio.CancelledError) for item in outcomes):
            return "stopped"
        results = [item for item in outcomes if not isinstance(item, BaseException)]
        if cancel.is_set() or any(r.stopped for _n, _att, r, _p, _pt, _pb, _iso in results):
            return "stopped"

        blocked_results: list[tuple[int, dict[str, Any], dict[str, Any], Path, str, bool]] = []
        blocked_item: tuple[int, dict[str, Any], dict[str, Any], Path, str, bool] | None = None
        failed_error = next((str(item) for item in outcomes if isinstance(item, Exception)), None)
        if any(
            isinstance(item, RunweldError)
            and item.code in (
                "review-recovery-blocked",
                "attempt-recovery-blocked",
                "worker-stalled",
                "worker-inactive",
                "worker-check-running",
                "worker-uncertain",
            )
            for item in outcomes
        ):
            needs_insp = getattr(self, "_needs_inspection", None)
            if isinstance(needs_insp, set):
                needs_insp.add(task_ref.full_id)

        # Integrate and process completed phases sequentially in ascending phase_n order so their
        # commits land deterministically and their territories are released before grant evaluation.
        results.sort(key=lambda item: item[0])
        for phase_n, att, res, parsed, phase_tree, phase_branch, is_isolated in results:
            if not res.ok or parsed is None:
                if not failed_error:
                    failed_error = f"phase {phase_n} failed: {res.error}"
                continue
            if parsed["status"] == "blocked":
                blocked_results.append((phase_n, att, parsed, phase_tree, phase_branch, is_isolated))
                continue

            if is_isolated:
                already_integrated = (
                    parsed.get("_integrated_head") == att.get("result_head")
                    and bool(att.get("result_head"))
                )
                if already_integrated:
                    integrated_commits = list(parsed["commits"])
                else:
                    try:
                        integrated_commits = cherry_pick_commits(tree, st_now["branch"], list(parsed["commits"]))
                    except RunweldError as exc:
                        conflict_msg = (
                            f"Phase {phase_n} cherry-pick conflict integrating `{phase_branch}` into `{st_now['branch']}`: "
                            f"{exc.message} (phase worktree preserved at {phase_tree})"
                        )
                        with db.transaction() as conn:
                            conn.execute(
                                "UPDATE task_attempts SET error = ? "
                                "WHERE task_pk = ? AND id = ? AND status = 'done' AND applied_at IS NULL",
                                (conflict_msg, task_ref.pk, att["id"]),
                            )
                        self._record_blocker(
                            task_ref,
                            stage="build",
                            subkey=f"phase-{phase_n}",
                            parsed={
                                "reason": "integration_conflict",
                                "question": conflict_msg,
                                "paths": [],
                            },
                            phase=phase_n,
                            attempt_id=None,
                        )
                        failed_error = failed_error or conflict_msg
                        continue
                    integrated_head = head_sha(tree)
                    updated_parsed = {**parsed, "commits": integrated_commits, "_integrated_head": integrated_head}
                    updated_json = json.dumps(updated_parsed)
                    with db.transaction() as conn:
                        conn.execute(
                            "UPDATE task_attempts SET result_head = ?, result_json = ? "
                            "WHERE task_pk = ? AND id = ? AND status = 'done' AND applied_at IS NULL",
                            (integrated_head, updated_json, task_ref.pk, att["id"]),
                        )
                    att = {**att, "result_head": integrated_head, "result_json": updated_json}
                    parsed = updated_parsed
            else:
                integrated_commits = list(parsed["commits"])

            commands = []
            for dec in parsed.get("decisions") or []:
                commands.append(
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
                )

            rep_args = ["build", "phase", "report", str(phase_n), tid, "--became", parsed["became"]]
            for sha in integrated_commits:
                rep_args.extend(["--commit", sha])
            for cmd_key, outcome in (parsed.get("checks") or {}).items():
                rep_args.extend(["--check", cmd_key, outcome])
            if parsed.get("interfaces"):
                rep_args.extend(["--interfaces", parsed["interfaces"]])
            try:
                apply_result(task_ref, att, [*commands, rep_args, ["build", "phase", "done", str(phase_n), tid]])
            except RunweldError as exc:
                failed_error = failed_error or exc.message
            else:
                if is_isolated:
                    try:
                        remove_phase_worktree(
                            task_ref.project, phase_tree=phase_tree, phase_branch=phase_branch, task_id=tid,
                        )
                    except (OSError, RunweldError):
                        pass

        for phase_n, att, parsed, phase_tree, phase_branch, is_isolated in blocked_results:
            isolated_has_commits = False
            before_head = ""
            if is_isolated:
                try:
                    meta = json.loads(att.get("assignment_json") or "{}")
                    before_head = str(meta.get("before_head") or "")
                except ValueError:
                    before_head = ""
                res_head = str(att.get("result_head") or "")
                if res_head and not is_ancestor(tree, res_head, head_sha(tree)):
                    isolated_has_commits = True

            auto_granted = False
            if not isolated_has_commits and parsed.get("reason") == "needs_grant" and parsed.get("paths"):
                req_paths = _validate_auto_grant_paths(parsed.get("paths"))
                if req_paths:
                    cur_st = load_state(task_ref)
                    ph = next((p for p in cur_st["plan"]["phases"] if p["n"] == phase_n), None)
                    if ph is not None and ph.get("status") == "in progress":
                        existing_grants = list(ph.get("grants") or [])
                        owned_roots = list(ph.get("territory") or []) + existing_grants
                        new_paths = [p for p in req_paths if not path_inside_roots(p, owned_roots)]
                        turns_used = sum(
                            decision.get("phase") == phase_n and decision.get("by") == "engine"
                            and str(decision.get("answer") or "").startswith("Auto-granted ")
                            for decision in cur_st["decisions"]
                        )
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
                                commands = [["build", "grant", str(phase_n), rp, tid] for rp in new_paths]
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
                                commands.append(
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
                                )
                                apply_result(task_ref, att, commands)
                                self._emit("task.updated", {"task_uid": task_ref.full_id, "task_id": tid})
                                auto_granted = True
                                if is_isolated and before_head and _can_clean_unused_phase_worktree(phase_tree, before_head):
                                    try:
                                        remove_phase_worktree(
                                            task_ref.project, phase_tree=phase_tree, phase_branch=phase_branch, task_id=tid,
                                        )
                                    except (OSError, RunweldError):
                                        pass
                            except RunweldError:
                                auto_granted = False
            if not auto_granted and blocked_item is None:
                blocked_item = (phase_n, att, parsed, phase_tree, phase_branch, is_isolated)

        if blocked_item is not None:
            phase_n, att, parsed, phase_tree, phase_branch, is_isolated = blocked_item
            blk_attempt_id: int | None = att["id"]
            blk_parsed = parsed
            before_head = ""
            if is_isolated:
                try:
                    meta = json.loads(att.get("assignment_json") or "{}")
                    before_head = str(meta.get("before_head") or "")
                except ValueError:
                    before_head = ""
                res_head = str(att.get("result_head") or "")
                if res_head and not is_ancestor(tree, res_head, head_sha(tree)):
                    blk_attempt_id = None
                    q = str(parsed.get("question") or "").strip()
                    blk_parsed = {
                        **parsed,
                        "question": f"{q} (phase worktree preserved at {phase_tree} on branch `{phase_branch}`)".strip(),
                    }
            self._record_blocker(
                task_ref,
                stage="build",
                subkey=f"phase-{phase_n}",
                parsed=blk_parsed,
                phase=phase_n,
                attempt_id=blk_attempt_id,
            )
            if (
                is_isolated
                and blk_attempt_id is not None
                and before_head
                and _can_clean_unused_phase_worktree(phase_tree, before_head)
            ):
                try:
                    remove_phase_worktree(
                        task_ref.project, phase_tree=phase_tree, phase_branch=phase_branch, task_id=tid,
                    )
                except (OSError, RunweldError):
                    pass
        if failed_error is not None:
            self._last_errors[task_ref.full_id] = failed_error
            return "failed"
        if blocked_item is not None:
            return "waiting_human"
        return "continue"
