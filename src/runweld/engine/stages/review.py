"""Review stage (Stage 5) orchestration: shell checks, reviewer, fix loop, and deferred verifier."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable

from runweld.core.io import atomic_write_text
from runweld.core.machine import active_round_number
from runweld.core.models import TaskRef
from runweld.core.schema import resolve_role_executor
from runweld.core.structured import (
    format_output_schema,
    validate_implementer_fix,
    validate_reviewer,
    validate_verifier,
)
from runweld.engine.handoff import _fmt_exec, _knowledge_block
from runweld.engine.results import apply_result
from runweld.engine.stages.build import _infer_commits, _is_test_only_path
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.git_ops.verify import (
    changed_files_range,
    dirty_paths,
    head_sha,
    is_ancestor,
    tracked_dirty_paths,
    tracked_worktree_fingerprint,
)
from runweld.guides.loader import load_role_guide
from runweld.prompts import render_prompt
from runweld.state.store import task_worktree_path
from runweld.workflow.review import (
    MAX_FIXES_PER_CYCLE,
    _open_fix,
    _review_assignment,
    checks_satisfied,
    open_defects_and_failures,
    prior_cycle_review_notes,
)


class ReviewStageMixin:
    """Mixin for Stage 5 (`review`) orchestration."""

    async def _drive_review_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 5 (`review`): shell checks, then full-access reviewer, fix loop, and deferred verifier."""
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

                def _check_fix_post(parsed: dict[str, Any], before_head: str, output_head: str) -> list[str]:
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
                apply_result(task_ref, attempt, [rep_args, ["review", "fix", "done", tid]])
            else:
                await self._run_cli(["review", "fix", "done", tid], cwd=tree, env_extra=env)
            return "continue"

        all_chk, missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)
        exp_assign, exp_range, scope = _review_assignment(st, cycle, cur_head, tree=tree)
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

        auto_cases = [c for c in st["plan"]["done_cases"] if not c["manual"]]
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

        # Phase A1: run missing shell checks in parallel first while the worktree is untouched,
        # before the full-access reviewer runs and may create untracked diagnostic fixtures.
        if missing_chk:
            check_jobs: list[Awaitable[dict[str, Any]]] = [
                self._run_shell_check(
                    task_ref,
                    st,
                    cycle_id=cycle["id"],
                    cmd_str=cmd_str,
                    cur_head=cur_head,
                    cancel_event=cancel,
                )
                for cmd_str in missing_chk
            ]
            settled = await asyncio.gather(*check_jobs, return_exceptions=True)
            if cancel.is_set():
                return "stopped"
            for item in settled:
                if isinstance(item, Exception):
                    raise item
            for item in settled:
                if isinstance(item, BaseException):
                    raise item
            return "continue"

        # Phase A2: run full-access reviewer once shell checks are recorded on this HEAD;
        # defer heavy E2E verifier until checks + reviewer are clean (or fix budget is exhausted).
        if not reviewed:
            ec = resolve_role_executor(st["run"], "reviewer", reviewer_scope=scope)
            r_brief_path = tdir / "briefs" / f"reviewer-{exp_assign}.md"
            r_kn_lines = ([kn_block] if kn_block else []) + prior_cycle_review_notes(st, cycle)
            r_prompt = render_prompt(
                "reviewer",
                task_id=tid,
                assignment=exp_assign,
                executor=_fmt_exec(ec),
                worktree=str(tree),
                branch=st["branch"],
                commit_range=exp_range,
                range_scope=f" ({scope.title()})" if st["run"].get("tiers") else "",
                spec_file=str(tdir / "spec.md"),
                plan_file=str(tdir / "plan.md"),
                knowledge_block="\n".join(r_kn_lines),
                output_instructions=format_output_schema("reviewer"),
                role_guide=load_role_guide("reviewer").strip(),
            )
            before_tracked_fp = tracked_worktree_fingerprint(tree)

            def _check_reviewer_post(_parsed: dict[str, Any], _before_head: str, _output_head: str) -> list[str]:
                after_fp = tracked_worktree_fingerprint(tree)
                if after_fp != before_tracked_fp:
                    touched = tracked_dirty_paths(tree)
                    detail = f" ({', '.join(touched[:5])})" if touched else ""
                    return [
                        f"reviewer must not modify tracked repository files or commits{detail}; "
                        "restore tracked files and report findings instead"
                    ]
                return []

            attempt, r_res, r_parsed = await self._run_structured_attempt(
                task_ref,
                st,
                stage="review",
                subkey=f"review-{exp_assign}",
                role="reviewer",
                schema_kind="reviewer",
                prompt=r_prompt,
                brief_path=r_brief_path,
                validator=lambda d, r: validate_reviewer(d, raw_text=r),
                post_check=_check_reviewer_post,
                read_only=False,
                full_access=True,
                cycle_id=cycle["id"],
                cancel_event=cancel,
                target_head=cur_head,
                review_target={"assignment": exp_assign, "range": exp_range, "scope": scope, "executor": ec},
            )
            if cancel.is_set() or r_res.stopped:
                return "stopped"
            if not r_res.ok or r_parsed is None:
                self._last_errors[task_ref.full_id] = r_res.error or "reviewer runner failed"
                return "failed"

            commands = []
            for f in r_parsed.get("findings") or []:
                f_args = [
                    "review",
                    "finding",
                    tid,
                    "--assignment",
                    exp_assign,
                    "--range",
                    exp_range,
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
                commands.append(f_args)
            commands.append(["review", "complete", tid, "--assignment", exp_assign, "--range", exp_range])
            apply_result(task_ref, attempt, commands, registry=self.registry)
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

            attempt, v_res, v_parsed = await self._run_structured_attempt(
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
                target_head=cur_head,
            )
            if cancel.is_set() or v_res.stopped:
                return "stopped"
            if not v_res.ok or v_parsed is None:
                self._last_errors[task_ref.full_id] = v_res.error or "verifier runner failed"
                return "failed"

            commands = []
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
                commands.append(v_args)
            apply_result(task_ref, attempt, commands)
            return "continue"

        pq = st["judge"].get("pending_question")
        if pq and not pq.get("answer"):
            return "waiting_human"

        from runweld.engine.task_terminal import append_task_timeline

        rn = active_round_number(st)
        step_label = f"Round {rn} (judge)" if rn is not None else "judge"
        handoff_ev: dict[str, Any] = {
            "kind": "stage.changed",
            "stage": "judge",
            "display_stage": f"round-{rn}" if rn is not None else "judge",
            "step": step_label,
            "msg": f"Stage: {step_label}",
        }
        if rn is not None:
            handoff_ev["round"] = rn
        append_task_timeline(task_ref, handoff_ev)
        return await self._drive_judge_step(task_ref, st, cancel)
