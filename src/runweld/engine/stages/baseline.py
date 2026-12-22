"""Stage 3 autonomous baseline preflight orchestration: setup, check slots, verifier baseline mode, and notifications."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
from typing import Any

from runweld.core.baseline import build_baseline_plan, evaluate_baseline
from runweld.core.io import atomic_write_text, sha256_json
from runweld.core.machine import record_history
from runweld.core.models import TaskRef
from runweld.core.schema import resolve_role_executor, utc_now
from runweld.core.structured import format_output_schema, validate_baseline_verifier
from runweld.engine.handoff import _fmt_exec, _knowledge_block
from runweld.engine.results import apply_result, run_commands
from runweld.engine.status import queue_run_notice
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge, redact_secret_text
from runweld.git_ops.verify import (
    head_sha,
    require_on_branch,
    tracked_dirty_paths,
    tracked_worktree_fingerprint,
)
from runweld.prompts import render_prompt
from runweld.state import db
from runweld.state.store import load_state, mutate_state, read_task_run_toml, task_worktree_path
from runweld.workflow.baseline import probe_baseline_environment, write_baseline_log
from runweld.workflow.review import verify_secret_values
from runweld.workflow.workspace import run_task_setup, task_setup_lock

MAX_BASELINE_PLANNER_REPAIRS = 2

_SHELL_CONFIG_ERROR_RE = re.compile(
    r"(?:^|\n)(?:/bin/sh|sh|bash|zsh):\s*.*(?:"
    r"syntax error|not found|no such file|permission denied|unexpected|bad substitution"
    r")",
    re.I,
)
_CLI_FLAG_ERROR_RE = re.compile(
    r"(?:unrecognized arguments:|unknown option:|invalid option|no such option:)",
    re.I,
)


def classify_baseline_shell_failure(
    exit_code: int,
    output: str,
    *,
    is_setup: bool = False,
) -> str:
    """Classify a non-zero baseline shell exit into a fault category."""
    if exit_code in (126, 127):
        return "config_error"
    text = output or ""
    if _SHELL_CONFIG_ERROR_RE.search(text) or _CLI_FLAG_ERROR_RE.search(text):
        return "config_error"
    if is_setup:
        return "environment_error"
    return "base_failure"


def _first_detail_line(text: str, fallback: str, *, max_len: int = 240) -> str:
    for line in (text or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:max_len]
    return fallback[:max_len]


def _format_baseline_runtime_block(live_run: dict[str, Any], st: dict[str, Any]) -> str:
    runtime = live_run.get("runtime") if isinstance(live_run.get("runtime"), dict) else {}
    alloc = st.get("alloc") if isinstance(st.get("alloc"), dict) else {}
    lines: list[str] = []
    for key in ("workspace", "setup", "dev", "url", "e2e"):
        val = runtime.get(key)
        if val:
            lines.append(f"- `{key}`: `{val}`")
    if runtime.get("port"):
        port = alloc.get("port")
        lines.append(f"- `port`: enabled" + (f" (`RUNWELD_PORT={port}`)" if port is not None else ""))
    if runtime.get("data_dir"):
        data_dir = alloc.get("data_dir")
        lines.append(f"- `data_dir`: enabled" + (f" (`RUNWELD_DATA_DIR={data_dir}`)" if data_dir else ""))
    env_files = list(runtime.get("env_files") or [])
    if env_files:
        lines.append(f"- `env_files`: {', '.join(f'`{f}`' for f in env_files)}")
    return "\n".join(lines) if lines else "- No extra runtime settings configured."


def _format_baseline_verifier_steps_block(
    verifier_steps: list[dict[str, Any]],
    live_run: dict[str, Any],
    done_cases: list[dict[str, Any]],
) -> str:
    requirements = live_run.get("requirements") if isinstance(live_run.get("requirements"), dict) else {}
    verification = live_run.get("verification") if isinstance(live_run.get("verification"), dict) else {}
    done_by_n = {int(c["n"]): c for c in done_cases if isinstance(c, dict) and "n" in c}
    blocks: list[str] = []
    for step in verifier_steps:
        sid = step["id"]
        kind = step["kind"]
        lines = [f"### `{sid}` ({kind})"]
        if kind == "requirement":
            req_name = str(step.get("requirement") or "")
            recipe = str(requirements.get(req_name) or "").strip()
            lines.append(f"- Requirement name: `{req_name}`")
            lines.append(f"- Recipe: {recipe}")
        elif kind == "verification":
            case_n = step.get("case")
            case_obj = done_by_n.get(int(case_n)) if case_n is not None else None
            if case_obj:
                lines.append(f"- Done #{case_n}: {case_obj.get('text', '')}")
            scenario = verification.get(str(case_n)) if case_n is not None else None
            if isinstance(scenario, dict):
                lines.append("```json")
                lines.append(json.dumps(scenario, indent=2, ensure_ascii=False))
                lines.append("```")
        elif kind == "e2e":
            lines.append(f"- E2E command: `{step.get('command') or ''}`")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def format_baseline_planner_repair_prompt(
    task_ref: TaskRef,
    config_error_steps: list[dict[str, Any]],
) -> str:
    """Format a concise repair prompt for the hot Planner session (no numeric cap in prose)."""
    lines = [
        "Baseline preflight on the clean `base` revision detected configuration error(s) in `<task>/run.toml` "
        "or planner-authored commands:",
        "",
    ]
    for step in config_error_steps:
        cmd_part = f" (`{step['command']}`)" if step.get("command") else ""
        detail = redact_secret_text(task_ref.project, str(step.get("detail") or "command/configuration error"))
        lines.append(f"- `{step['id']}`{cmd_part}: {detail}")
        if step.get("log_path"):
            lines.append(f"  Log: `{step['log_path']}`")
    lines.extend([
        "",
        "Fix the broken command(s), requirement recipe(s), or verification setup in `<task>/run.toml` "
        "(and update `plan.md` / `summary.md` if needed), then return `ready_for_plan_gate` so Runweld "
        "can selectively re-run only the affected baseline steps before Iron Gate #1.",
    ])
    return "\n".join(lines)


class BaselineStageMixin:
    """Mixin for Stage 3 (`plan`) autonomous baseline preflight orchestration."""

    async def _run_baseline_setup_step(
        self,
        task_ref: TaskRef,
        live_run: dict[str, Any],
        cancel: asyncio.Event,
    ) -> dict[str, Any]:
        """Run task setup for baseline preflight under the setup lock, returning setup info."""
        with task_setup_lock(task_ref):
            st_cur = load_state(task_ref)
            # Baseline only schedules setup when invalidated (new base/env/config or prior failure),
            # so force re-execution instead of short-circuiting on stale alloc.setup_done.
            alloc = st_cur.setdefault(
                "alloc",
                {"port": None, "data_dir": None, "setup_done": False, "setup_files": [], "managed_files": []},
            )
            alloc["setup_done"] = False
            alloc.pop("setup_revision", None)
            setup_task = asyncio.create_task(
                asyncio.to_thread(
                    run_task_setup,
                    task_ref,
                    st_cur,
                    cancelled=cancel.is_set,
                    run_cfg=live_run,
                )
            )
            try:
                info = await asyncio.shield(setup_task)
            except asyncio.CancelledError:
                cancel.set()
                await asyncio.gather(setup_task, return_exceptions=True)
                raise
            except RunweldError:
                with mutate_state(task_ref) as mst:
                    mst_alloc = mst.setdefault("alloc", {})
                    mst_alloc["setup_done"] = False
                    mst_alloc.pop("setup_revision", None)
                raise
            if cancel.is_set():
                raise asyncio.CancelledError
            with mutate_state(task_ref) as mst:
                mst["alloc"] = st_cur["alloc"]
            return info

    def _notify_baseline_failure(
        self,
        task_ref: TaskRef,
        evaluation: dict[str, Any],
        *,
        repairs_exhausted: bool = False,
    ) -> None:
        """Immediately record a durable operator notification with secret-free log links and retry/accept commands."""
        from runweld.engine.task_terminal import append_task_timeline

        tid = task_ref.task_id
        failed_objs = [s for s in evaluation.get("steps") or [] if s.get("blocking_failure")]
        header = (
            "Baseline preflight failed after automatic config repair attempts were exhausted"
            if repairs_exhausted
            else "Baseline preflight failed on clean base"
        )
        parts: list[str] = [header]
        for step in failed_objs[:5]:
            fault = step.get("fault_category") or step.get("status") or "failed"
            detail = redact_secret_text(
                task_ref.project,
                _first_detail_line(str(step.get("detail") or ""), f"{step['id']} {step['status']}"),
            )
            log_suffix = f" (log: {step['log_path']})" if step.get("log_path") else ""
            parts.append(f"- {step['id']} [{fault}]: {detail}{log_suffix}")
        cause = "\n".join(parts)

        action_lines = [f"Retry: runweld plan baseline run {tid}"]
        if failed_objs:
            first_id = failed_objs[0]["id"]
            action_lines.append(
                f'Or accept known failure: runweld plan baseline accept {tid} --step {first_id} '
                '--reason "<why>" --by "<Human>" --words "<acceptance>"'
            )
        next_action = " | ".join(action_lines)

        st_now = load_state(task_ref)
        queue_run_notice(task_ref, "blocked", cause, next_action, state=st_now)
        append_task_timeline(
            task_ref,
            {
                "kind": "baseline.failed",
                "stage": st_now["stage"],
                "status": evaluation["status"],
                "failed_steps": [s["id"] for s in failed_objs],
                "msg": header,
            },
        )

    def _record_baseline_step_cmd(
        self,
        tid: str,
        *,
        step_id: str,
        status: str,
        base_sha: str,
        env_json_str: str,
        fault: str | None = None,
        exit_code: int | None = None,
        detail: str | None = None,
        log_path: str | None = None,
        keep_running: bool = True,
    ) -> list[str]:
        cmd = [
            "plan",
            "baseline",
            "record",
            tid,
            "--step",
            step_id,
            "--status",
            status,
            "--base",
            base_sha,
            "--env-json",
            env_json_str,
        ]
        if keep_running:
            cmd.append("--keep-running")
        if fault:
            cmd.extend(["--fault", fault])
        if exit_code is not None:
            cmd.extend(["--exit-code", str(exit_code)])
        if detail:
            cmd.extend(["--detail", detail])
        if log_path:
            cmd.extend(["--log", log_path])
        return cmd

    async def _run_baseline_preflight(
        self,
        task_ref: TaskRef,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Execute selective baseline preflight on clean `base` and persist all step results."""
        from runweld.engine.task_terminal import append_task_timeline

        cancel = cancel_event or asyncio.Event()
        st = load_state(task_ref)
        if st["stage"] not in ("plan", "spec"):
            raise RunweldError(
                "invalid-baseline-stage",
                f"baseline preflight requires stage `plan` (current stage: `{st['stage']}`)",
                f"run `runweld next {task_ref.task_id}` to inspect the current stage",
            )

        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        base_sha = str(st["base"])

        require_on_branch(tree, st["branch"])
        cur_head = head_sha(tree)
        if cur_head != base_sha:
            raise RunweldError(
                "baseline-dirty-base",
                f"baseline preflight requires HEAD ({cur_head[:12]}) to match task base ({base_sha[:12]})",
                f"reset or check out clean base {base_sha[:12]} before running baseline preflight",
            )
        dirty = tracked_dirty_paths(tree)
        if dirty:
            raise RunweldError(
                "baseline-dirty-base",
                f"baseline preflight requires a clean tracked worktree (dirty: {', '.join(dirty[:5])})",
                "discard or stash tracked worktree modifications before running baseline preflight",
            )

        live_run, _ = read_task_run_toml(tdir, fallback=st["run"], allow_pending=True)
        phases = list(st["plan"].get("phases") or [])
        done_cases = list(st["plan"].get("done_cases") or [])
        project_required = list((st.get("project_requirements") or {}).get("required") or [])
        expected = build_baseline_plan(tree, live_run, phases, done_cases, project_required)
        env_fp = probe_baseline_environment(tree, live_run, probe_tools=True)
        env_json_str = json.dumps(env_fp, ensure_ascii=False)

        bl = st["plan"].get("baseline") if isinstance(st["plan"].get("baseline"), dict) else None
        evaluation = evaluate_baseline(bl, expected, base_sha=base_sha, env_fingerprint=env_fp)

        # Zero expected steps: mark clean base verified without invoking any workers.
        if not expected:
            if evaluation["blocks_approval"]:
                now = utc_now()
                with mutate_state(task_ref) as mst:
                    mst_bl = mst["plan"].get("baseline")
                    if not isinstance(mst_bl, dict):
                        mst_bl = {"steps": {}, "accepted_failures": {}, "repair_attempts": 0}
                        mst["plan"]["baseline"] = mst_bl
                    mst_bl.setdefault("steps", {})
                    mst_bl.setdefault("accepted_failures", {})
                    mst_bl["status"] = "passed"
                    mst_bl["base_sha"] = base_sha
                    mst_bl["env"] = {
                        "digest": str(env_fp.get("digest") or ""),
                        "tools": dict(env_fp.get("tools") or {}),
                        "lockfiles": dict(env_fp.get("lockfiles") or {}),
                        "probed_tools": True,
                    }
                    mst_bl["last_error"] = None
                    mst_bl["updated_at"] = now
                    record_history(mst, "plan.baseline.run", "passed (0 steps)")
                st = load_state(task_ref)
                evaluation = evaluate_baseline(
                    st["plan"].get("baseline"), expected, base_sha=base_sha, env_fingerprint=env_fp
                )
            return {
                "ok": True,
                "outcome": "passed",
                "stopped": False,
                "baseline": evaluation,
                "config_error_steps": [],
            }

        # Reuse all valid steps on resume when nothing needs to run.
        if not evaluation["steps_to_run"] and not evaluation["blocks_approval"]:
            return {
                "ok": True,
                "outcome": "passed",
                "stopped": False,
                "baseline": evaluation,
                "config_error_steps": [],
            }

        # Mark baseline preflight as running and record history so prior notices resolve.
        now = utc_now()
        with mutate_state(task_ref) as mst:
            mst_bl = mst["plan"].get("baseline")
            if not isinstance(mst_bl, dict):
                mst_bl = {
                    "status": "running",
                    "base_sha": base_sha,
                    "env": env_fp,
                    "steps": {},
                    "accepted_failures": {},
                    "repair_attempts": 0,
                    "last_error": None,
                    "updated_at": now,
                }
                mst["plan"]["baseline"] = mst_bl
            else:
                mst_bl["status"] = "running"
                mst_bl["base_sha"] = base_sha
                mst_bl["env"] = {
                    "digest": str(env_fp.get("digest") or ""),
                    "tools": dict(env_fp.get("tools") or {}),
                    "lockfiles": dict(env_fp.get("lockfiles") or {}),
                    "probed_tools": True,
                }
                mst_bl["updated_at"] = now
            record_history(mst, "plan.baseline.run", f"steps={len(evaluation['steps_to_run'])}")

        def _settle_baseline_status() -> dict[str, Any]:
            st_now = load_state(task_ref)
            raw_bl = st_now["plan"].get("baseline")
            eval_input = {**raw_bl, "status": "pending"} if isinstance(raw_bl, dict) else raw_bl
            settled_eval = evaluate_baseline(
                eval_input,
                expected,
                base_sha=base_sha,
                env_fingerprint=env_fp,
            )
            with mutate_state(task_ref) as mst:
                mst_bl = mst["plan"].get("baseline")
                if isinstance(mst_bl, dict):
                    mst_bl["status"] = settled_eval["status"]
                    mst_bl["updated_at"] = utc_now()
            return settled_eval

        status_settled = False

        def _stopped_result() -> dict[str, Any]:
            nonlocal status_settled
            stopped_eval = _settle_baseline_status()
            status_settled = True
            return {
                "ok": False,
                "outcome": "stopped",
                "stopped": True,
                "baseline": stopped_eval,
                "config_error_steps": [],
            }

        try:
            append_task_timeline(
                task_ref,
                {
                    "kind": "baseline.started",
                    "stage": st["stage"],
                    "steps_to_run": list(evaluation["steps_to_run"]),
                    "msg": f"Baseline preflight: running {len(evaluation['steps_to_run'])} step(s) on {base_sha[:12]}",
                },
            )
            self._emit(
                "baseline.started",
                {
                    "task_uid": task_ref.full_id,
                    "task_id": tid,
                    "base_sha": base_sha,
                    "steps_to_run": list(evaluation["steps_to_run"]),
                },
            )

            steps_by_id = {s["id"]: s for s in evaluation["steps"]}
            steps_to_run_objs = [steps_by_id[sid] for sid in evaluation["steps_to_run"] if sid in steps_by_id]
            setup_steps = [s for s in steps_to_run_objs if s["executor"] == "setup"]
            check_steps = [s for s in steps_to_run_objs if s["executor"] == "check_slot"]
            verifier_steps = [s for s in steps_to_run_objs if s["executor"] == "verifier"]

            setup_failed = False

            # 1. Task setup step
            for step in setup_steps:
                if cancel.is_set():
                    return _stopped_result()
                try:
                    info = await self._run_baseline_setup_step(task_ref, live_run, cancel)
                except asyncio.CancelledError:
                    return _stopped_result()
                except RunweldError as exc:
                    setup_failed = True
                    raw_msg = exc.message or "workspace setup failed"
                    exit_match = re.search(r"setup command exited (\d+):", raw_msg)
                    exit_code = int(exit_match.group(1)) if exit_match else 1
                    fault = classify_baseline_shell_failure(exit_code, raw_msg, is_setup=True)
                    log_path = write_baseline_log(task_ref, step["id"], raw_msg)
                    detail = redact_secret_text(task_ref.project, _first_detail_line(raw_msg, "workspace setup failed"))
                    run_commands(
                        task_ref,
                        [
                            self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="failed",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                fault=fault,
                                exit_code=exit_code,
                                detail=detail,
                                log_path=str(log_path),
                            )
                        ],
                    )
                else:
                    log_parts = [f"command: {info.get('setup_command') or '(allocation only)'}"]
                    if info.get("setup_skipped_reason"):
                        log_parts.append(f"note: {info['setup_skipped_reason']}")
                    if info.get("output"):
                        log_parts.append(str(info["output"]))
                    log_path = write_baseline_log(task_ref, step["id"], "\n".join(log_parts))
                    detail = info.get("setup_skipped_reason") or "Workspace setup completed"
                    run_commands(
                        task_ref,
                        [
                            self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="passed",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                exit_code=0,
                                detail=detail,
                                log_path=str(log_path),
                            )
                        ],
                    )

            # 2. Check-slot steps (full ∪ required + applicable [checks.phases])
            if not setup_failed and check_steps:
                runnable_checks: list[dict[str, Any]] = []
                immediate_cmds: list[list[str]] = []
                for step in check_steps:
                    if cancel.is_set():
                        return _stopped_result()
                    if not step["applicable"]:
                        reason = step.get("not_applicable_reason") or "Planned target does not exist on base yet"
                        log_path = write_baseline_log(
                            task_ref,
                            step["id"],
                            f"command: {step.get('command') or ''}\nstatus: not_applicable\nreason: {reason}\n",
                        )
                        immediate_cmds.append(
                            self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="not_applicable",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                detail=reason,
                                log_path=str(log_path),
                            )
                        )
                    elif step["invalid_syntax"]:
                        detail = f"Invalid shell syntax in command: {step.get('command') or ''}"
                        log_path = write_baseline_log(task_ref, step["id"], detail)
                        immediate_cmds.append(
                            self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="failed",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                fault="config_error",
                                exit_code=2,
                                detail=detail,
                                log_path=str(log_path),
                            )
                        )
                    elif step.get("missing_runner"):
                        detail = f"Missing runner `{step['missing_runner']}` for command: {step.get('command') or ''}"
                        log_path = write_baseline_log(task_ref, step["id"], detail)
                        immediate_cmds.append(
                            self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="failed",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                fault="config_error",
                                exit_code=127,
                                detail=detail,
                                log_path=str(log_path),
                            )
                        )
                    else:
                        runnable_checks.append(step)

                if immediate_cmds:
                    run_commands(task_ref, immediate_cmds)

                if runnable_checks:
                    st_chk = load_state(task_ref)
                    jobs = [
                        self._run_baseline_shell_check(
                            task_ref,
                            st_chk,
                            step_id=step["id"],
                            cmd_str=str(step["command"]),
                            base_sha=base_sha,
                            live_run=live_run,
                            cancel_event=cancel,
                        )
                        for step in runnable_checks
                    ]
                    settled = await asyncio.gather(*jobs, return_exceptions=True)
                    if cancel.is_set():
                        return _stopped_result()
                    for item in settled:
                        if isinstance(item, BaseException):
                            raise item

                    for step, res_item in zip(runnable_checks, settled, strict=True):
                        assert isinstance(res_item, dict)
                        code = int(res_item["exit_code"])
                        log_path_str = str(res_item["log_path"])
                        redacted_out = str(res_item.get("output") or "")
                        att_id = int(res_item["attempt"]["id"])
                        if code == 0:
                            rec_cmd = self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="passed",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                exit_code=0,
                                detail=f"Passed (exit 0): {step['command']}",
                                log_path=log_path_str,
                            )
                        else:
                            fault = classify_baseline_shell_failure(code, redacted_out, is_setup=False)
                            detail = _first_detail_line(redacted_out, f"Exited {code}: {step['command']}")
                            rec_cmd = self._record_baseline_step_cmd(
                                tid,
                                step_id=step["id"],
                                status="failed",
                                base_sha=base_sha,
                                env_json_str=env_json_str,
                                fault=fault,
                                exit_code=code,
                                detail=detail,
                                log_path=log_path_str,
                            )
                        with db.transaction() as conn:
                            run_commands(task_ref, [rec_cmd])
                            conn.execute(
                                "UPDATE task_attempts SET applied_at = ? WHERE id = ? AND applied_at IS NULL",
                                (utc_now(), att_id),
                            )

            # 3. Fresh Secondary `verifier` in `baseline` mode for [requirements], [verification], and E2E readiness
            if not setup_failed and verifier_steps:
                if cancel.is_set():
                    return _stopped_result()
                st_v = load_state(task_ref)
                v_ec = resolve_role_executor(live_run, "verifier")
                kn_block = _knowledge_block(load_project_knowledge(task_ref.project))
                verifier_step_ids = [s["id"] for s in verifier_steps]
                v_sig = sha256_json(
                    [base_sha, env_fp.get("digest"), [s["scope_fingerprint"] for s in verifier_steps]]
                )[:12]
                v_subkey = f"baseline-verify-{v_sig}"
                v_brief_path = tdir / "briefs" / f"{v_subkey}.md"
                v_prompt = render_prompt(
                    "baseline-verifier",
                    task_id=tid,
                    executor=_fmt_exec(v_ec),
                    worktree=str(tree),
                    base_sha=base_sha,
                    task_dir=str(tdir),
                    knowledge_block=kn_block,
                    output_instructions=format_output_schema("baseline_verifier", expected_steps=verifier_step_ids),
                    runtime_block=_format_baseline_runtime_block(live_run, st_v),
                    steps_block=_format_baseline_verifier_steps_block(verifier_steps, live_run, done_cases),
                )
                atomic_write_text(v_brief_path, v_prompt)
                secret_values = verify_secret_values(task_ref)
                before_tracked_fp = tracked_worktree_fingerprint(tree)

                def _check_baseline_verifier_post(
                    _parsed: dict[str, Any], _before_head: str, output_head: str
                ) -> list[str]:
                    errs: list[str] = []
                    cur = head_sha(tree)
                    if output_head != base_sha or cur != base_sha:
                        errs.append(
                            f"baseline verifier must not move HEAD (expected base {base_sha[:12]}, "
                            f"got output={output_head[:12]}, HEAD={cur[:12]})"
                        )
                    if tracked_worktree_fingerprint(tree) != before_tracked_fp:
                        touched = tracked_dirty_paths(tree)
                        detail = f" ({', '.join(touched[:5])})" if touched else ""
                        errs.append(
                            f"baseline verifier must not modify tracked repository files{detail}; "
                            "restore tracked files and report readiness only"
                        )
                    return errs

                v_att, v_res, v_parsed = await self._run_structured_attempt(
                    task_ref,
                    st_v,
                    stage="plan",
                    subkey=v_subkey,
                    role="verifier",
                    schema_kind="baseline_verifier",
                    prompt=v_prompt,
                    brief_path=v_brief_path,
                    validator=lambda d, r: validate_baseline_verifier(
                        d,
                        expected_steps=verifier_step_ids,
                        secrets=secret_values,
                        raw_text=r,
                    ),
                    post_check=_check_baseline_verifier_post,
                    read_only=False,
                    full_access=True,
                    cancel_event=cancel,
                    target_head=base_sha,
                )
                if cancel.is_set() or v_res.stopped:
                    return _stopped_result()
                if not v_res.ok or v_parsed is None:
                    raise RunweldError(
                        "baseline-verifier-failed",
                        v_res.error or "baseline verifier worker failed",
                    )

                v_cmds: list[list[str]] = []
                for item in v_parsed.get("steps") or []:
                    step_id = str(item["id"])
                    log_body_parts: list[str] = []
                    if item.get("detail"):
                        log_body_parts.append(str(item["detail"]))
                    if item.get("log"):
                        log_body_parts.append(str(item["log"]))
                    log_path_str: str | None = None
                    if log_body_parts:
                        log_path_str = str(write_baseline_log(task_ref, step_id, "\n\n".join(log_body_parts)))
                    v_cmds.append(
                        self._record_baseline_step_cmd(
                            tid,
                            step_id=step_id,
                            status=str(item["status"]),
                            base_sha=base_sha,
                            env_json_str=env_json_str,
                            fault=item.get("fault_category"),
                            detail=item.get("detail"),
                            log_path=log_path_str,
                        )
                    )
                apply_result(task_ref, v_att, v_cmds)

            # 4. Final evaluation & status persistence (clear transient "running" marker before evaluating)
            final_eval = _settle_baseline_status()
            status_settled = True
        finally:
            if not status_settled:
                _settle_baseline_status()

        st_final = load_state(task_ref)

        failed_objs = [s for s in final_eval["steps"] if s["blocking_failure"]]
        if not final_eval["blocks_approval"]:
            outcome = "passed"
            config_error_steps: list[dict[str, Any]] = []
        elif failed_objs and all(s.get("fault_category") == "config_error" for s in failed_objs):
            outcome = "config_error"
            config_error_steps = failed_objs
        else:
            outcome = "blocked"
            config_error_steps = [s for s in failed_objs if s.get("fault_category") == "config_error"]

        append_task_timeline(
            task_ref,
            {
                "kind": "baseline.finished",
                "stage": st_final["stage"],
                "status": final_eval["status"],
                "outcome": outcome,
                "msg": f"Baseline preflight {final_eval['status']} ({base_sha[:12]})",
            },
        )
        self._emit(
            "baseline.finished",
            {
                "task_uid": task_ref.full_id,
                "task_id": tid,
                "status": final_eval["status"],
                "outcome": outcome,
                "baseline": final_eval,
            },
        )
        return {
            "ok": outcome == "passed",
            "outcome": outcome,
            "stopped": False,
            "baseline": final_eval,
            "config_error_steps": config_error_steps,
        }
