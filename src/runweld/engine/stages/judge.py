"""Judge and Land stage (Stage 6) orchestration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from typing import Any

from runweld.core.defect_history import (
    BLOCKING_SEVERITIES,
    analyze_defect_history,
    format_judge_history_lines,
)
from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.schema import resolve_role_executor
from runweld.core.skills import format_task_skills_block
from runweld.core.structured import (
    discover_worktree_cli_commands,
    format_output_schema,
    unplanned_blocking_changes,
    validate_judge,
    validate_lander,
)
from runweld.engine.attempts import guard_branch_divergence
from runweld.engine.handoff import _fmt_exec, _knowledge_block, _sanitize_guide_markdown
from runweld.engine.results import apply_result, result_payload, run_commands
from runweld.engine.status import queue_run_notice
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.factory.config import load_project_knowledge
from runweld.git_ops.land_finish import land_history_requires_summary
from runweld.git_ops.verify import dirty_paths, head_sha, tracked_dirty_paths, tracked_worktree_fingerprint
from runweld.guides.loader import load_role_guide
from runweld.prompts import render_prompt
from runweld.state import db
from runweld.state.store import load_state, task_worktree_path
from runweld.workflow.build import judge_round_count
from runweld.workflow.judge import (
    _current_land_backup,
    _require_judge_passed,
    format_judge_open_items,
    validate_judge_plan_refs,
)
from runweld.workflow.review import (
    check_integrity_brief_lines,
    inspect_check_integrity,
    judge_coverage_lines,
    judge_verify_lines,
    open_defects_and_failures,
    review_check_notes,
    verified_passing_check_lines,
)


class JudgeStageMixin:
    """Mixin for Stage 6 (`judge` + `land`) orchestration."""

    async def _drive_judge_step(self, task_ref: TaskRef, st: dict[str, Any], cancel: asyncio.Event) -> str:
        """Execute Stage 6 (workspace-write `judge` + hybrid `land` with `lander`) and stop cleanly at `human-gate`."""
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
        land_subkey = f"land-c{cycle['id']}"
        land_attempt = next((
            item for item in reversed(db.list_attempts(task_ref.pk))
            if item["role"] == "lander" and (
                item["subkey"] == land_subkey or item["subkey"].startswith(f"{land_subkey}-repair-")
            )
        ), None)
        landing_pending = bool(
            land_attempt and last and last.get("cycle") == cycle["id"]
            and (last["kind"] == "pass" or last.get("stopped"))
        )
        if (
            not landing_pending and last and last.get("cycle") == cycle["id"]
            and (last["kind"] == "pass" or last.get("stopped")) and not same_scope
        ):
            raise RunweldError(
                "land-target-changed", "HEAD changed after the judge verdict and before landing",
                "restore the judged revision or review the current revision and obtain a fresh verdict",
            )
        needs_verdict = not landing_pending and (
            not same_scope or last.get("kind") in ("question", "evidence-owed")
        )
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
            blocking_item_ids = [
                i["id"]
                for i in open_items
                if i.get("severity") in BLOCKING_SEVERITIES or i.get("kind") in ("check", "verify")
            ]
            analysis = analyze_defect_history(st, cycle=cycle, head=cur_head)
            require_escalation = bool(analysis["requires_human_escalation"] and not (pq and pq.get("answer")))
            ec = resolve_role_executor(st["run"], "judge")
            verdict_seq = len(verdicts) + 1
            j_subkey = f"judge-c{cycle['id']}" if verdict_seq == 1 else f"judge-c{cycle['id']}-v{verdict_seq}"
            j_brief_path = tdir / "briefs" / f"judge-cycle-{cycle['id']}.md"
            j_integrity = inspect_check_integrity(st, tdir, tree, head=cur_head)
            j_kn_lines = (
                ([kn_block] if kn_block else [])
                + review_check_notes(st, cycle, cur_head)
                + check_integrity_brief_lines(st, tdir, tree, head=cur_head, report=j_integrity)
                + verified_passing_check_lines(cycle, cur_head, task_dir=tdir)
            )
            j_prompt = render_prompt(
                "judge",
                task_id=tid,
                cycle_id=cycle["id"],
                executor=_fmt_exec(ec),
                worktree=str(tree),
                branch=st["branch"],
                head=cur_head,
                spec_file=str(tdir / "spec.md"),
                plan_file=str(tdir / "plan.md"),
                knowledge_block="\n".join(j_kn_lines),
                skills_block=format_task_skills_block(st["run"].get("skills") or [], role="judge"),
                question_answer_block=(f"- **Human answer to question:** {pq['answer']}" if pq and pq.get("answer") else ""),
                note_block="",
                items_block="\n".join([
                    *format_judge_open_items(open_items),
                    *format_judge_history_lines(analysis),
                    *judge_coverage_lines(st, cycle),
                    *judge_verify_lines(st, cycle, cur_head, tdir / "artifacts"),
                ]),
                output_instructions=format_output_schema(
                    "judge",
                    is_first=is_first,
                    open_item_ids=open_item_ids,
                    require_human_escalation=require_escalation,
                ),
                role_guide=load_role_guide("judge").strip(),
            )
            atomic_write_text(j_brief_path, j_prompt)

            before_tracked_fp = tracked_worktree_fingerprint(tree)

            def _check_judge_post(j_parsed: dict[str, Any], _before_head: str, _output_head: str) -> list[str]:
                errs: list[str] = []
                after_fp = tracked_worktree_fingerprint(tree)
                if after_fp != before_tracked_fp:
                    touched = tracked_dirty_paths(tree)
                    detail = f" ({', '.join(touched[:5])})" if touched else ""
                    errs.append(
                        f"judge must not modify tracked repository files or commits{detail}; "
                        "restore tracked files and emit a verdict instead"
                    )
                if j_parsed.get("verdict") != "evidence-owed":
                    errs.extend(
                        validate_judge_plan_refs(
                            list(j_parsed.get("changes") or []),
                            st=st,
                            task_dir=tdir,
                            tree=tree,
                        )
                    )
                return errs

            # Use workspace-write sandbox (not danger-full-access) so judge can run
            # diagnostic commands and write temp/untracked fixtures inside the worktree,
            # task dir, and temp dir without unrestricted host filesystem access.
            # tracked_worktree_fingerprint above enforces strict immutability of tracked
            # repository files and HEAD as defense-in-depth.
            tmp_dir = tempfile.gettempdir()
            attempt, res, parsed = await self._run_structured_attempt(
                task_ref,
                st,
                stage="judge",
                subkey=j_subkey,
                role="judge",
                schema_kind="judge",
                prompt=j_prompt,
                brief_path=j_brief_path,
                validator=lambda d, r: validate_judge(
                    d,
                    is_first=is_first,
                    open_item_ids=open_item_ids,
                    blocking_item_ids=blocking_item_ids,
                    require_human_escalation=require_escalation,
                    raw_text=r,
                ),
                post_check=_check_judge_post,
                read_only=False,
                full_access=False,
                extra_add_dirs=[tmp_dir, str(Path(tmp_dir).resolve())],
                cycle_id=cycle["id"],
                cancel_event=cancel,
                target_head=cur_head,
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
            report_text = parsed["report"]
            notes_list = list(parsed.get("notes") or [])
            changes_list = list(parsed.get("changes") or []) if v_kind != "evidence-owed" else []
            downgraded = False
            if v_kind == "pass":
                live_integrity = inspect_check_integrity(st, tdir, tree, head=cur_head)
                if live_integrity["blocking"]:
                    blk_items = live_integrity["blocking"]
                    item_lines = [
                        f"- `{it['id']}` ({it['category']}) `{it['path']}`: `{it['old_value']}` -> `{it['new_value']}` — {it['summary']}"
                        for it in blk_items
                    ]
                    approve_cmds = [
                        f'runweld review deviation approve {tid} --item {it["id"]} --by "<name>" --reason "..."'
                        for it in blk_items
                    ]
                    cause = (
                        f"Judge verdict `pass` blocked by {len(blk_items)} unplanned check/baseline weakening item(s) "
                        f"at HEAD {cur_head[:12]}:\n" + "\n".join(item_lines)
                    )
                    next_step = (
                        "Revert/fix the weakened checks or explicitly approve each item: "
                        + " ; ".join(approve_cmds)
                        + f" — then resume with `runweld run {tid}`."
                    )
                    self._record_blocker(
                        task_ref,
                        stage="judge",
                        subkey=j_subkey,
                        parsed={
                            "reason": "check_integrity",
                            "question": cause,
                            "items": blk_items,
                            "next_step": next_step,
                            "head": cur_head,
                        },
                        attempt_id=attempt["id"],
                    )
                    queue_run_notice(task_ref, "blocked", cause, next_step, state=load_state(task_ref))
                    return "waiting_human"
                blocking_changes = unplanned_blocking_changes(changes_list)
                if blocking_changes:
                    downgraded = True
                    v_kind = "round"
                    report_text = (
                        f"Mechanically downgraded from pass to round due to {len(blocking_changes)} "
                        f"unplanned behavior change(s). {report_text}"
                    )
                    notes_list = [
                        {
                            "text": f"Unplanned behavior change outside plan/spec: {ch['behavior']}",
                            "cause": "off-plan",
                        }
                        for ch in blocking_changes
                    ]
            v_args = ["judge", "verdict", v_kind, tid, "--report", report_text]
            if v_kind == "evidence-owed":
                v_args.extend(["--owed", parsed["owed"]])
                if parsed.get("reviewer_scope"):
                    v_args.extend(["--reviewer-scope", parsed["reviewer_scope"]])
                for c_num in parsed.get("cases") or []:
                    v_args.extend(["--case", str(c_num)])
                for dec in parsed.get("decisions") or []:
                    v_args.extend(["--decide", dec["id"], dec["action"], dec["reason"]])
            else:
                if is_first or parsed.get("predicted"):
                    engine_name = str(attempt.get("provider") or ec.get("provider") or "runweld")
                    v_args.extend(["--engine", engine_name])
                    if parsed.get("predicted"):
                        v_args.extend(["--predicted", parsed["predicted"]])
                if parsed.get("retro"):
                    v_args.extend(["--retro", parsed["retro"]])
                if parsed.get("retro_reason"):
                    v_args.extend(["--retro-reason", parsed["retro_reason"]])
                for dec in parsed.get("decisions") or []:
                    v_args.extend(["--decide", dec["id"], dec["action"], dec["reason"]])
                if changes_list:
                    v_args.extend(["--changes-json", json.dumps(changes_list, ensure_ascii=False)])
                if v_kind == "round":
                    for note in notes_list:
                        v_args.extend(["--note", note["text"], note["cause"]])
                    if not downgraded and parsed.get("question"):
                        v_args.extend(["--question", parsed["question"]])
                elif v_kind == "question":
                    v_args.extend(["--question", parsed["question"]])

            apply_result(task_ref, attempt, [v_args])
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
            prior_judge_rounds = judge_round_count(st)
            max_auto = factory_config.factory_max_auto_rounds(task_ref.project.factory)
            if prior_judge_rounds >= max_auto:
                self._record_blocker(
                    task_ref,
                    stage="judge",
                    subkey=f"judge-c{cycle['id']}",
                    parsed={
                        "reason": "max_auto_rounds",
                        "verdict_index": len(verdicts) - 1,
                        "question": (
                            f"Judge requested another fix round after {prior_judge_rounds} judge round(s) "
                            f"(automatic limit={max_auto}): {str(last.get('report') or '')[:240]}. "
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
        _require_judge_passed(st, tdir / "artifacts")
        if guard_branch_divergence(
            self, task_ref, st, stage="judge", subkey=f"land-c{cycle['id']}-divergence", tree=tree
        ):
            return "waiting_human"
        backup = _current_land_backup(st, last)
        if backup is None:
            await self._run_cli(["judge", "land", "backup", tid], cwd=tree, env_extra=env)
            st = load_state(task_ref)
            backup = _current_land_backup(st, last)
        if backup is None:
            raise RunweldError("no-backup", "no backup is recorded for the landed verdict")

        fin_cfg = st["run"].get("finish") or {}
        fin_how = str(fin_cfg.get("how") or "ff-only")
        fin_target = str(fin_cfg.get("target") or "main")
        require_merge_message = fin_how != "ff-only"

        lander_ec = resolve_role_executor(st["run"], "lander")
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

        def _check_lander_post(parsed: dict[str, Any], _before_head: str, output_head: str) -> list[str]:
            if not parsed.get("history_note") and land_history_requires_summary(tree, st["base"], output_head):
                return ["'history_note' is required and must explain why the final history contains multiple commits"]
            return []

        extra_cli_commands = discover_worktree_cli_commands(tree)

        l_att, l_res, l_parsed = await self._run_structured_attempt(
            task_ref,
            st,
            stage="judge",
            subkey=land_subkey,
            role="lander",
            schema_kind="lander",
            prompt=land_prompt,
            brief_path=land_brief_path,
            validator=lambda d, r: validate_lander(
                d,
                require_merge_message=require_merge_message,
                extra_cli_commands=extra_cli_commands,
                raw_text=r,
            ),
            post_check=_check_lander_post,
            read_only=False,
            cycle_id=cycle["id"],
            cancel_event=cancel,
            target_head=None if landing_pending else last["head"],
        )
        if l_res.stopped or cancel.is_set():
            return "stopped"
        if not l_res.ok or l_parsed is None:
            self._last_errors[task_ref.full_id] = l_res.error or "lander runner failed"
            return "failed"

        record_args = ["judge", "land", "record", tid, "--backup", backup["branch"], "--head", l_att["result_head"]]
        if l_parsed.get("history_note"):
            record_args.extend(["--summary", l_parsed["history_note"]])
        apply_result(task_ref, l_att, [record_args])

        msg_args: list[str] = []
        if l_parsed.get("merge_message"):
            msg_args = ["--message", l_parsed["merge_message"]]
        elif require_merge_message:
            msg_args = ["--message", f"{st['id']}: {st['goal'][:72]}"]
        clean_guide = _sanitize_guide_markdown(l_parsed["guide"])
        try:
            with db.transaction():
                result_payload(task_ref, l_att)
                run_commands(task_ref, [
                    ["judge", "land", "verify", tid],
                    ["human-gate", "page", "write", tid, "--guide", clean_guide, *msg_args],
                ])
        except RunweldError as exc:
            if exc.code != "land-tree-mismatch" or head_sha(tree) != l_att["result_head"] or dirty_paths(tree):
                raise
            code, _, _ = await self._run_cli(["judge", "land", "revert", tid], cwd=tree, env_extra=env, check=False)
            if code:
                raise
            self._last_errors[task_ref.full_id] = f"land verify failed (reverted to backup): {exc.message}"
            return "failed"
        return "waiting_human"
