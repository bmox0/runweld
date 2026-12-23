"""Review stage (Stage 5) orchestration: shell checks, reviewer, fix loop, and deferred verifier."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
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
from runweld.engine.attempts import guard_branch_divergence
from runweld.engine.handoff import _fmt_exec, _knowledge_block
from runweld.engine.results import apply_result, run_commands
from runweld.engine.stages.build import _infer_commits
from runweld.engine.status import queue_run_notice
from runweld.factory.config import load_project_knowledge, redact_secret_text
from runweld.git_ops.verify import (
    dirty_paths,
    head_sha,
    tracked_dirty_paths,
    tracked_worktree_fingerprint,
)
from runweld.guides.loader import load_role_guide
from runweld.prompts import render_prompt
from runweld.state.store import load_state, task_worktree_path
from runweld.workflow.review import (
    _open_fix,
    _review_assignment,
    blocking_check_failures,
    check_integrity_brief_lines,
    checks_satisfied,
    current_verify_results,
    earlier_capture_paths,
    expected_review_requirements,
    inspect_check_integrity,
    missing_verify_cases,
    prior_cycle_review_notes,
    render_fix_brief,
    review_check_notes,
    review_coverage_satisfied,
    review_routing_analysis,
    reviewer_scope_block,
    should_skip_empty_diff_review,
    verification_history,
    verified_passing_check_lines,
    verify_brief_lines,
    verify_secret_values,
)


class ReviewStageMixin:
    """Mixin for Stage 5 (`review`) orchestration."""

    def _block_review_checks(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        cycle: dict[str, Any],
        cur_head: str,
        blocked_checks: list[dict[str, Any]],
    ) -> str:
        tid = task_ref.task_id
        classes = [str(c.get("classification") or "unknown") for c in blocked_checks]
        if "environment_error" in classes:
            blocker_reason = "environment_error"
            header = "Review check blocked on environment error (no Fix or Judge round created)"
        elif "transient_error" in classes:
            blocker_reason = "transient_error"
            header = "Review check failed again after bounded transient retry (no Fix or Judge round created)"
        else:
            blocker_reason = "unknown_check_failure"
            header = "Review check failed with ambiguous signature and no passing baseline (no Fix created)"

        lines = [header]
        evidence_entries: list[dict[str, Any]] = []
        for rec in blocked_checks[:5]:
            cls = str(rec.get("classification") or "unknown")
            reason = redact_secret_text(task_ref.project, str(rec.get("reason") or f"exit {rec.get('exit_code')}"))
            ev = rec.get("evidence") if isinstance(rec.get("evidence"), dict) else {}
            excerpt = redact_secret_text(task_ref.project, str(ev.get("excerpt") or ""))
            log_path = ev.get("log_path") or rec.get("log")
            unc = redact_secret_text(task_ref.project, str(rec.get("uncertainty") or ""))
            entry = f"- `{rec['cmd']}` [{cls}]: {reason}"
            if excerpt:
                first_line = excerpt.splitlines()[0][:180]
                entry += f" | {first_line}"
            if unc:
                entry += f" | uncertainty: {unc}"
            if log_path:
                entry += f" (log: {log_path})"
            lines.append(entry)
            evidence_entries.append({
                "cmd": rec["cmd"],
                "classification": cls,
                "reason": reason,
                "excerpt": excerpt,
                "log_path": log_path,
                "uncertainty": unc or None,
                "next_step": rec.get("next_step"),
            })

        cause = "\n".join(lines)
        first_next = str(blocked_checks[0].get("next_step") or "").replace("<task>", tid).strip()
        resume_cmd = f"runweld run {tid} --clear-blocker"
        next_step = f"{first_next} | Resume: {resume_cmd}" if first_next and resume_cmd not in first_next else (first_next or f"Repair the issue and resume with `{resume_cmd}`.")

        self._record_blocker(
            task_ref,
            stage="review",
            subkey=f"check-c{cycle['id']}",
            parsed={
                "reason": blocker_reason,
                "question": cause,
                "checks": [str(c["cmd"]) for c in blocked_checks],
                "classifications": classes,
                "evidence": evidence_entries,
                "next_step": next_step,
                "head": cur_head,
            },
        )
        queue_run_notice(task_ref, "blocked", cause, next_step, state=load_state(task_ref))
        return "waiting_human"

    def _block_unavailable_requirements(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        cycle: dict[str, Any],
        cur_head: str,
        not_reached: list[dict[str, Any]],
    ) -> str:
        tid = task_ref.task_id
        verification_cfg = (st.get("run") or {}).get("verification") or {}
        case_nums = sorted(int(r["case"]) for r in not_reached)
        reqs: list[str] = []
        lines = ["Verification blocked on unavailable requirement(s) for dependent Done case(s):"]
        for rec in sorted(not_reached, key=lambda item: int(item["case"])):
            case_n = int(rec["case"])
            scenario = verification_cfg.get(str(case_n)) if isinstance(verification_cfg, dict) else None
            needs = list(scenario.get("needs") or []) if isinstance(scenario, dict) else []
            for need in needs:
                if need not in reqs:
                    reqs.append(need)
            detail = redact_secret_text(task_ref.project, str(rec.get("detail") or "requirement unavailable"))
            needs_str = f" (needs: {', '.join(needs)})" if needs else ""
            lines.append(f"- Done #{case_n}{needs_str}: {detail}")
        cause = "\n".join(lines)
        next_step = f"Restore the unavailable requirement(s) and re-verify affected Done case(s) with `runweld run {tid} --clear-blocker`."
        self._record_blocker(
            task_ref,
            stage="review",
            subkey=f"verify-req-c{cycle['id']}",
            parsed={
                "reason": "requirement_unavailable",
                "question": cause,
                "cases": case_nums,
                "requirements": reqs,
                "next_step": next_step,
                "head": cur_head,
            },
        )
        queue_run_notice(task_ref, "blocked", cause, next_step, state=load_state(task_ref))
        return "waiting_human"

    async def _drive_review_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute one autonomous step in Stage 5 (`review`): shell checks, then workspace-write reviewer, fix loop, and deferred verifier."""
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
                prompt = render_fix_brief(
                    task_ref,
                    st,
                    cycle,
                    fix,
                    executor=_fmt_exec(ec),
                    knowledge_block=kn_block,
                    output_instructions=format_output_schema("implementer_fix"),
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
        reviewed = review_coverage_satisfied(st, cycle, cur_head, exp_assign, exp_range)

        artifacts_dir = tdir / "artifacts"
        rec_cases = current_verify_results(st, cycle, cur_head, artifacts_dir)
        missing = missing_verify_cases(st, cycle, cur_head, artifacts_dir, rec_cases)
        missing_case_objs = [c for c in st["plan"]["done_cases"] if c["n"] in missing]
        missing_cases = [c["n"] for c in missing_case_objs]

        # Check clean inputs before the reviewer can create diagnostic fixtures.
        if missing_chk:
            if guard_branch_divergence(
                self, task_ref, st, stage="review", subkey=f"review-c{cycle['id']}-divergence", tree=tree
            ):
                return "waiting_human"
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
            st_after = load_state(task_ref)
            cycle_after = st_after["review"]["cycles"][-1]
            blocked_after = blocking_check_failures(st_after, cycle_after, cur_head)
            if blocked_after:
                return self._block_review_checks(task_ref, st_after, cycle_after, cur_head, blocked_after)
            return "continue"

        # Never invoke Reviewer or open a Fix when checks are blocked on environment/transient/unbaselined unknown faults.
        blocked_checks = blocking_check_failures(st, cycle, cur_head)
        if blocked_checks:
            return self._block_review_checks(task_ref, st, cycle, cur_head, blocked_checks)

        # Phase A2: run workspace-write reviewer once shell checks are recorded on this HEAD;
        # defer heavy E2E verifier until checks + reviewer are clean (or fix budget is exhausted).
        if not reviewed:
            if guard_branch_divergence(
                self, task_ref, st, stage="review", subkey=f"review-c{cycle['id']}-divergence", tree=tree
            ):
                return "waiting_human"
            if should_skip_empty_diff_review(cycle, cur_head, exp_range):
                from runweld.engine.task_terminal import append_task_timeline

                run_commands(task_ref, [["review", "complete", tid, "--assignment", exp_assign, "--range", exp_range]])
                append_task_timeline(
                    task_ref,
                    {
                        "kind": "review.skipped",
                        "stage": "review",
                        "assignment": exp_assign,
                        "range": exp_range,
                        "msg": f"Skipped reviewer on empty commit range {exp_range}",
                    },
                )
                return "continue"
            ec = resolve_role_executor(st["run"], "reviewer", reviewer_scope=scope)
            r_brief_path = tdir / "briefs" / f"reviewer-{exp_assign}.md"
            integrity_rep = inspect_check_integrity(st, tdir, tree, head=cur_head)
            if integrity_rep["blocking"]:
                from runweld.engine.task_terminal import append_task_timeline

                append_task_timeline(
                    task_ref,
                    {
                        "kind": "review.check_integrity",
                        "stage": "review",
                        "head": cur_head,
                        "count": len(integrity_rep["blocking"]),
                        "msg": (
                            f"Pre-review check/baseline integrity detected {len(integrity_rep['blocking'])} "
                            f"unplanned weakening item(s) at {cur_head[:12]}"
                        ),
                    },
                )
            r_kn_lines = (
                ([kn_block] if kn_block else [])
                + prior_cycle_review_notes(st, cycle)
                + review_check_notes(st, cycle, cur_head)
                + check_integrity_brief_lines(st, tdir, tree, head=cur_head, report=integrity_rep)
                + verified_passing_check_lines(cycle, cur_head, task_dir=tdir)
            )
            expected_req_items = expected_review_requirements(st, tdir) if scope == "full" else []
            expected_req_ids = [item["id"] for item in expected_req_items]
            scope_block = reviewer_scope_block(
                st,
                cycle,
                tdir,
                scope=scope,
                commit_range=exp_range,
                reqs=expected_req_items,
            )
            r_prompt = render_prompt(
                "reviewer",
                task_id=tid,
                assignment=exp_assign,
                executor=_fmt_exec(ec),
                worktree=str(tree),
                branch=st["branch"],
                commit_range=exp_range,
                range_scope=f" ({scope.title()})",
                spec_file=str(tdir / "spec.md"),
                plan_file=str(tdir / "plan.md"),
                knowledge_block="\n".join(r_kn_lines),
                scope_block=scope_block,
                output_instructions=format_output_schema("reviewer", scope=scope, expected_reqs=expected_req_ids),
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

            # Use workspace-write sandbox (not danger-full-access) so reviewer can run
            # diagnostic commands and write temp/untracked fixtures inside the worktree,
            # task dir, and temp dir without unrestricted host filesystem access.
            # tracked_worktree_fingerprint above enforces strict immutability of tracked
            # repository files and HEAD as defense-in-depth.
            tmp_dir = tempfile.gettempdir()
            req_checks = list(((st.get("run") or {}).get("checks") or {}).get("required") or [])
            attempt, r_res, r_parsed = await self._run_structured_attempt(
                task_ref,
                st,
                stage="review",
                subkey=f"review-{exp_assign}",
                role="reviewer",
                schema_kind="reviewer",
                prompt=r_prompt,
                brief_path=r_brief_path,
                validator=lambda d, r: validate_reviewer(
                    d,
                    expected_reqs=expected_req_ids,
                    scope=scope,
                    required_checks=req_checks,
                    raw_text=r,
                ),
                post_check=_check_reviewer_post,
                read_only=False,
                full_access=False,
                extra_add_dirs=[tmp_dir, str(Path(tmp_dir).resolve())],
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
                    "--severity",
                    f["severity"],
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
            complete_args = ["review", "complete", tid, "--assignment", exp_assign, "--range", exp_range]
            if r_parsed.get("coverage"):
                complete_args.extend(["--coverage-json", json.dumps(r_parsed["coverage"], ensure_ascii=False)])
            commands.append(complete_args)
            apply_result(task_ref, attempt, commands, registry=self.registry)
            return "continue"

        routing = review_routing_analysis(st, cycle, cur_head)
        if routing["can_open_fix"]:
            if guard_branch_divergence(
                self, task_ref, st, stage="review", subkey=f"review-c{cycle['id']}-divergence", tree=tree
            ):
                return "waiting_human"
            await self._run_cli(["review", "fix", "start", tid], cwd=tree, env_extra=env)
            return "continue"
        if routing["stop_local_fix"] and routing["fixable_items"] and not routing["pending_evidence_owed"]:
            from runweld.engine.task_terminal import append_task_timeline

            append_task_timeline(
                task_ref,
                {
                    "kind": "review.escalated",
                    "stage": "review",
                    "cycle": cycle["id"],
                    "same_area_churn": routing["same_area_churn"],
                    "requires_human_escalation": routing["requires_human_escalation"],
                    "reasons": routing["escalation_reasons"],
                    "msg": (
                        "Stopped local Fix loop and escalating to Judge: "
                        + ("; ".join(routing["escalation_reasons"]) or "recurrence or same-area churn")
                    ),
                },
            )
        if failed_req:
            self._last_errors[task_ref.full_id] = f"mandatory check(s) failed: {', '.join(failed_req)}"
            return "failed"

        # Phase B: checks + reviewer are clean (or fix budget exhausted); run deferred E2E verifier once on this HEAD.
        if missing_cases:
            if guard_branch_divergence(
                self, task_ref, st, stage="review", subkey=f"verify-c{cycle['id']}-divergence", tree=tree
            ):
                return "waiting_human"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            v_ec = resolve_role_executor(st["run"], "verifier")
            v_brief_path = tdir / "briefs" / f"verify-cycle-{cycle['id']}.md"
            runtime_lines, case_lines = verify_brief_lines(st, missing_case_objs)
            v_kn_lines = (
                ([kn_block] if kn_block else [])
                + runtime_lines
                + verified_passing_check_lines(cycle, cur_head, task_dir=tdir)
            )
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
            secret_values = verify_secret_values(task_ref)
            prior_captures = {n: earlier_capture_paths(verification_history(st, n)) for n in missing_cases}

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
                    run_cfg=st["run"],
                    artifacts=artifacts_dir,
                    secrets=secret_values,
                    prior_captures=prior_captures,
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
                    "--steps-json",
                    json.dumps(item["steps"]),
                ]
                if item.get("width") is not None:
                    v_args.extend(["--width", str(item["width"])])
                commands.append(v_args)
            apply_result(task_ref, attempt, commands)
            return "continue"

        not_reached_cases = [r for r in rec_cases.values() if r.get("outcome") == "not-reached"]
        if not_reached_cases:
            return self._block_unavailable_requirements(task_ref, st, cycle, cur_head, not_reached_cases)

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
