"""Reactive preparation (hot Planner + parallel Scouts + Prototyper), spec/plan drafting, stage transitions, and handoffs."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
from typing import Any

from runweld.core.io import atomic_write_text, read_task_text
from runweld.core.machine import has_open_questions, question_text, record_history, transition
from runweld.core.models import TaskRef
from runweld.core.schema import effective_task_title, resolve_role_executor, utc_now, validate_task_title
from runweld.core.skills import (
    discover_skills,
    format_available_skills_block,
    format_task_skills_block,
    resolve_requested_skills,
)
from runweld.core.structured import (
    format_output_schema,
    validate_planner_turn,
    validate_prototyper,
    validate_scout,
)
from runweld.engine.attempts import require_executor_selection
from runweld.engine.handoff import (
    _fmt_exec,
    _format_durable_discovery_context,
    _knowledge_block,
    _normalize_planner_session,
    is_state_synthesized_handoff,
    write_durable_handoff,
)
from runweld.engine.results import apply_result, attempt_assignment, run_commands
from runweld.engine.stages.baseline import (
    MAX_BASELINE_PLANNER_REPAIRS,
    format_baseline_planner_repair_prompt,
)
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.guides.loader import load_role_guide, load_stage_guide
from runweld.prompts import render_prompt
from runweld.state import db
from runweld.state.repos.resource_slots import tickets
from runweld.state.store import (
    TASK_RUN_FILENAME,
    effective_task_run,
    load_state,
    mutate_state,
    read_task_run_toml,
    require_task_workspace,
    task_worktree_path,
)
from runweld.workflow.spec_plan import (
    _is_placeholder_plan,
    _is_placeholder_spec,
    _validate_summary,
    _validate_task_spec,
    compute_live_plan_revision,
    parse_plan_markdown,
    plan_readiness,
    run_contract_problems,
)

AUTO_PLAN_PROMPT = (
    "Draft the specification (`spec.md`, if lasting product rules change — or write `none`), "
    "the implementation plan (`plan.md`), and the concise summary (`summary.md`) for Iron Gate #1."
)
AUTO_IMPORT_PLAN_PROMPT = (
    "An external plan was staged for this task (see `## Imported External Plan` in the context). "
    "Study it against the current repository (dispatch scouts if needed), preserve already-settled product "
    "and technical decisions without re-running unnecessary discovery, keep `plan.md` as-is if it already "
    "matches Runweld's standard 1:1 or adapt it cleanly into `plan.md` (phases, dependencies, territories, Done cases), "
    "check `spec.md` and `run.toml`, write a natural concise `summary.md` (<= 350 words), and return "
    "`ready_for_plan_gate` for Iron Gate #1 (or `ask_human` only if real ambiguities or conflicts remain)."
)
AUTO_PREP_PROMPT = (
    "Review the task goal and current context. Request scouts if you need codebase facts, "
    "request a prototyper if a throwaway preview helps, ask crisp structured questions if product "
    "decisions are needed, or author `spec.md` (if rules change), `plan.md`, and `summary.md` when ready for Iron Gate #1."
)

MAX_SCOUT_ROUNDS_PER_TURN = 2
MAX_PROTOTYPE_SPAWNS_PER_TURN = 1
MAX_PREP_LOOP_STEPS = 8


def _format_scout_report_markdown(label: str, focus: str, parsed: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# Scout Report: {label}",
        "",
        f"- **Focus:** {focus}",
        "",
        "## Summary",
        "",
        parsed["summary"],
    ]
    if parsed.get("findings"):
        lines.extend(["", "## Findings", ""])
        for item in parsed["findings"]:
            lines.append(f"- {item}")
    if parsed.get("files"):
        lines.extend(["", "## Files", ""])
        for fpath in parsed["files"]:
            lines.append(f"- `{fpath}`")
    if parsed.get("risks"):
        lines.extend(["", "## Risks", ""])
        for risk in parsed["risks"]:
            lines.append(f"- {risk}")
    return "\n".join(lines).rstrip() + "\n"


def _load_scout_reports_block(tdir: Path) -> str:
    briefs_dir = tdir / "briefs"
    if not briefs_dir.is_dir():
        return ""
    reports = sorted(p for p in briefs_dir.glob("scout-*.md") if p.is_file())
    if not reports:
        return ""
    chunks: list[str] = []
    for path in reports:
        body = path.read_text(encoding="utf-8", errors="replace").strip()
        if not body:
            continue
        if len(body) > 4000:
            body = body[:4000].rstrip() + "\n...(truncated)"
        chunks.append(body)
    if not chunks:
        return ""
    return "## Scout Reports\n\n" + "\n\n---\n\n".join(chunks)


def _format_scout_batch_followup(reports: list[dict[str, Any]]) -> str:
    parts = ["Scout reports are ready:"]
    for item in reports:
        lines = [f"### Scout `{item['label']}` ({item['focus']})", f"Summary: {item['summary']}"]
        if item.get("findings"):
            lines.append("Findings:")
            lines.extend(f"- {f}" for f in item["findings"])
        if item.get("files"):
            lines.append("Files: " + ", ".join(f"`{f}`" for f in item["files"]))
        if item.get("risks"):
            lines.append("Risks:")
            lines.extend(f"- {r}" for r in item["risks"])
        lines.append(f"Saved report: `{item['path']}`")
        parts.append("\n".join(lines))
    parts.append(
        "Continue preparation using these verified findings: ask crisp questions (`ask_human`), "
        "request a throwaway prototype (`spawn_prototyper`), request follow-up scouts if critical gaps remain, "
        "or author `spec.md`, `plan.md`, and `summary.md` (`ready_for_plan_gate`)."
    )
    return "\n\n".join(parts)


class DraftingStageMixin:
    """Mixin for reactive preparation (hot Planner + Scouts + Prototyper), stage approvals/skips, and handoffs."""

    @staticmethod
    def _planner_session(st: dict[str, Any]) -> dict[str, Any]:
        return _normalize_planner_session(st)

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

    @staticmethod
    def _resolve_strict_artifact_path(tdir: Path, raw_path: str) -> tuple[Path | None, str | None]:
        """Verify a prototyper artifact exists strictly inside `<task_dir>/artifacts/` with no traversal or symlinks."""
        if tdir.is_symlink():
            return None, f"task directory `{tdir}` is a symlink; refusing prototyper artifact"
        raw_artifacts_dir = tdir / "artifacts"
        if raw_artifacts_dir.is_symlink():
            return None, f"prototyper artifacts directory `{raw_artifacts_dir}` is a symlink"
        if not raw_artifacts_dir.is_dir():
            return None, f"prototyper artifacts directory `{raw_artifacts_dir}` does not exist"
        try:
            tdir_real = tdir.resolve(strict=True)
            artifacts_root = raw_artifacts_dir.resolve(strict=True)
        except OSError as exc:
            return None, f"prototyper artifacts directory could not be resolved: {exc}"
        if artifacts_root != tdir_real / "artifacts":
            return None, f"prototyper artifacts directory `{raw_artifacts_dir}` resolves outside `{tdir_real / 'artifacts'}`"

        p = Path(raw_path)
        if ".." in p.parts:
            return None, f"prototyper artifact path {raw_path!r} escapes {artifacts_root}; '..' segments are not allowed"

        rel: Path | None = None
        if p.is_absolute():
            for base in (artifacts_root, raw_artifacts_dir):
                try:
                    rel = p.relative_to(base)
                    break
                except ValueError:
                    continue
            if rel is None:
                return None, f"prototyper artifact {raw_path!r} resolves outside {artifacts_root}"
        elif p.parts and p.parts[0] == "artifacts":
            rel = Path(*p.parts[1:]) if len(p.parts) > 1 else Path()
        else:
            rel = p

        if not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
            return None, f"prototyper artifact path {raw_path!r} must point to a file inside {artifacts_root}"

        cur = artifacts_root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return None, f"prototyper artifact {raw_path!r} traverses or points to a symlink inside {artifacts_root}"

        if not cur.exists():
            return None, f"prototyper artifact file {raw_path!r} does not exist under {artifacts_root}"
        if not cur.is_file():
            return None, f"prototyper artifact {raw_path!r} must be a regular file inside {artifacts_root}"
        try:
            resolved = cur.resolve(strict=True)
        except OSError as exc:
            return None, f"prototyper artifact {raw_path!r} could not be resolved: {exc}"
        if resolved == artifacts_root or not resolved.is_relative_to(artifacts_root):
            return None, f"prototyper artifact {raw_path!r} resolves outside {artifacts_root}"
        return resolved, None

    @staticmethod
    def _next_prep_subkey(task_ref: TaskRef, stage: str, queued_subkey: str = "") -> tuple[str, int]:
        from runweld.engine.supervisor import is_unstarted_dispatch
        from runweld.engine.worker import worker_result_path

        attempts = db.list_attempts(task_ref.pk)
        recover_stopped = getattr(db, "can_recover_stopped_result", lambda _attempt: False)

        def _turn_seq_for(base_subkey: str) -> int:
            m = re.search(r"-(\d+)$", base_subkey)
            if m:
                return max(1, int(m.group(1)))
            seq = sum(
                1
                for a in attempts
                if a["role"] == "planner"
                and "-repair-" not in (a.get("subkey") or "")
                and not is_unstarted_dispatch(a)
            )
            return max(1, seq)

        if queued_subkey:
            base = queued_subkey.rsplit("-repair-", 1)[0]
            return base, _turn_seq_for(base)

        for idx in range(len(attempts) - 1, -1, -1):
            att = attempts[idx]
            if att["role"] != "planner" or att["stage"] != stage:
                continue
            if att.get("applied_at"):
                break
            if is_unstarted_dispatch(att) or not att.get("assignment_json"):
                continue
            base = att["subkey"].rsplit("-repair-", 1)[0]
            if att["status"] in ("running", "done") or (
                att["status"] == "stopped"
                and recover_stopped(att)
                and worker_result_path(task_ref, att["id"]).is_file()
            ):
                return base, _turn_seq_for(base)
            # Preserve an active repair chain if a repair attempt was deferred by DaemonPaused.
            if att["status"] == "failed":
                try:
                    rejected = json.loads(att.get("result_json") or "{}")
                except ValueError:
                    rejected = {}
                has_repair_errors = isinstance(rejected, dict) and bool(rejected.get("repair_errors"))
                if has_repair_errors:
                    later = attempts[idx + 1 :]
                    has_deferred_repair = any(
                        a["role"] == "planner"
                        and a["stage"] == stage
                        and is_unstarted_dispatch(a)
                        and a["subkey"].startswith(f"{base}-repair-")
                        for a in later
                    )
                    if has_deferred_repair:
                        return base, _turn_seq_for(base)
            break

        prior_turns = sum(
            1
            for a in attempts
            if a["role"] == "planner"
            and "-repair-" not in (a.get("subkey") or "")
            and not is_unstarted_dispatch(a)
        )
        max_seq = 0
        for a in attempts:
            if a["role"] == "planner" and not is_unstarted_dispatch(a):
                base_sk = (a.get("subkey") or "").rsplit("-repair-", 1)[0]
                m = re.search(r"-(\d+)$", base_sk)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))
        turn_seq = max(prior_turns, max_seq) + 1
        return f"prep-{stage}-{turn_seq}", turn_seq

    @staticmethod
    def _ensure_stage_started(task_ref: TaskRef, st: dict[str, Any], stage: str) -> dict[str, Any]:
        tid = task_ref.task_id
        if stage == "clarify":
            if st["bug"]:
                if st["discovery"]["bug"]["status"] == "pending":
                    run_commands(task_ref, [["clarify", "bug", "start", tid]])
                    return load_state(task_ref)
            elif st["discovery"]["clarify"]["status"] == "pending":
                run_commands(task_ref, [["clarify", "start", tid]])
                return load_state(task_ref)
        elif stage == "prototype":
            if st["discovery"]["prototype"]["status"] == "pending":
                run_commands(task_ref, [["prototype", "start", tid]])
                return load_state(task_ref)
        elif stage in ("plan", "spec"):
            if st["stage"] == "spec" or st["plan"]["status"] == "pending":
                run_commands(task_ref, [["plan", "start", tid]])
                return load_state(task_ref)
        return st

    def _record_incoming_prep_message(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        stage: str,
        raw_message: str,
        *,
        request_id: str = "",
    ) -> dict[str, Any]:
        tid = task_ref.task_id
        st = self._ensure_stage_started(task_ref, st, stage)
        if stage == "clarify":
            bucket = st["discovery"]["bug"] if st["bug"] else st["discovery"]["clarify"]
            prefix = ["clarify", "bug", "save", tid] if st["bug"] else ["clarify", "save", tid]
        elif stage == "prototype":
            bucket = st["discovery"]["prototype"]
            prefix = ["prototype", "save", tid]
        else:
            now = utc_now()
            with mutate_state(task_ref) as mst:
                pl = mst["plan"]
                pl.setdefault("questions", [])
                pl.setdefault("qa", [])
                open_qs = list(pl.get("questions") or [])
                if has_open_questions(pl):
                    for q_item in open_qs:
                        q_txt = question_text(q_item).strip()
                        if not q_txt:
                            continue
                        entry: dict[str, Any] = {"question": q_txt, "answer": raw_message, "at": now}
                        if isinstance(q_item, dict):
                            if q_item.get("context"):
                                entry["context"] = q_item["context"]
                            if q_item.get("options"):
                                entry["options"] = list(q_item["options"])
                        pl["qa"].append(entry)
                    pl["questions"] = []
                else:
                    qa = pl["qa"]
                    if not (qa and isinstance(qa[-1], dict) and qa[-1].get("answer") == raw_message):
                        qa.append({"question": "Human input", "answer": raw_message, "at": now})
                pl["ready_for_approval"] = False
                if isinstance(pl.get("baseline"), dict):
                    pl["baseline"]["repair_attempts"] = 0
                if request_id:
                    ps = self._planner_session(mst)
                    ps["last_message_request_id"] = request_id
                    mst["planner_session"] = ps
                record_history(mst, "plan.message", raw_message[:80])
            return load_state(task_ref)

        with db.transaction():
            if has_open_questions(bucket):
                run_commands(task_ref, [[*prefix, "--clear-questions", f"--answer={raw_message}"]])
            else:
                qa = bucket.get("qa") or []
                if not (qa and isinstance(qa[-1], dict) and qa[-1].get("answer") == raw_message):
                    run_commands(task_ref, [[*prefix, "--question=Human input", f"--answer={raw_message}"]])
            if request_id:
                with mutate_state(task_ref) as mst:
                    ps = self._planner_session(mst)
                    ps["last_message_request_id"] = request_id
                    mst["planner_session"] = ps
        return load_state(task_ref)

    @staticmethod
    def _awaiting_planner_result(task_ref: TaskRef, stage: str) -> bool:
        return any(
            att["stage"] == stage and att["role"] == "planner" and att["status"] in ("running", "done")
            and att.get("assignment_json") and not att.get("applied_at")
            for att in db.list_attempts(task_ref.pk)
        )

    def _save_prep_message(
        self, task_ref: TaskRef, st: dict[str, Any], stage: str, text: str, request_id: str,
    ) -> dict[str, Any]:
        ps = self._planner_session(st)
        if request_id and ps["last_message_request_id"] == request_id:
            return st
        if not ps["queued_messages"] and not self._awaiting_planner_result(task_ref, stage):
            return self._record_incoming_prep_message(task_ref, st, stage, text, request_id=request_id)
        # Updating discovery before applying the Planner result would supersede its assignment.
        with mutate_state(task_ref) as mst:
            ps = self._planner_session(mst)
            ps["queued_messages"].append({"text": text, "request_id": request_id})
            ps["last_message_request_id"] = request_id
            mst["planner_session"] = ps
        return load_state(task_ref)

    def _apply_scout_batch(
        self,
        task_ref: TaskRef,
        cur_stage: str,
        gathered: list[Any],
        *,
        scout_reports_collected: list[dict[str, Any]],
        fallback_attempt: dict[str, Any] | None,
        cancel_event: asyncio.Event | None,
    ) -> tuple[list[dict[str, Any]], tuple[str, dict[str, Any] | None, bool] | None, BaseException | None]:
        """Apply ALL completed scouts first (C1) before reporting any failed/stopped/cancelled sibling."""
        from runweld.engine.task_terminal import append_task_timeline

        tdir = task_ref.task_dir
        uid = task_ref.full_id
        tid = task_ref.task_id
        briefs_dir = tdir / "briefs"
        briefs_dir.mkdir(parents=True, exist_ok=True)

        batch_reports: list[dict[str, Any]] = []
        cancelled_exc: BaseException | None = None
        first_error: tuple[str, dict[str, Any] | None, bool] | None = None

        for item in gathered:
            if isinstance(item, BaseException):
                if (
                    isinstance(item, asyncio.CancelledError)
                    or isinstance(item, RunweldError) and item.code == "executor-selection-required"
                ) and cancelled_exc is None:
                    cancelled_exc = item
                elif first_error is None:
                    first_error = (str(item) or type(item).__name__, fallback_attempt, False)
                continue
            scout_spec, s_att, s_res, s_parsed = item
            if s_res.ok and s_parsed is not None and not s_res.stopped:
                s_label = scout_spec["label"]
                report_path = briefs_dir / f"scout-{s_label}.md"
                atomic_write_text(
                    report_path,
                    _format_scout_report_markdown(s_label, scout_spec["focus"], s_parsed),
                )
                apply_result(task_ref, s_att, [])
                append_task_timeline(
                    task_ref,
                    {
                        "kind": "scout.finished",
                        "stage": cur_stage,
                        "label": s_label,
                        "attempt_id": s_att["id"],
                        "summary": s_parsed["summary"],
                        "msg": f"Scout {s_label}: {s_parsed['summary'][:100]}",
                    },
                )
                self._emit(
                    "scout.finished",
                    {
                        "task_uid": uid,
                        "task_id": tid,
                        "label": s_label,
                        "path": str(report_path),
                        "summary": s_parsed["summary"],
                    },
                )
                rep = {
                    "label": s_label,
                    "focus": scout_spec["focus"],
                    "path": str(report_path),
                    "summary": s_parsed["summary"],
                    "findings": list(s_parsed["findings"]),
                    "files": list(s_parsed["files"]),
                    "risks": list(s_parsed["risks"]),
                }
                batch_reports.append(rep)
                scout_reports_collected.append(rep)
            elif s_res.stopped:
                if first_error is None or not first_error[2]:
                    first_error = ("Stopped", s_att, True)
            else:
                if first_error is None:
                    first_error = (s_res.error or f"scout `{scout_spec['label']}` failed", s_att, False)

        if cancelled_exc is not None:
            return batch_reports, first_error, cancelled_exc
        if cancel_event is not None and cancel_event.is_set():
            return batch_reports, ("Stopped", first_error[1] if first_error else fallback_attempt, True), None
        return batch_reports, first_error, None

    def _apply_prototyper_result(
        self,
        task_ref: TaskRef,
        cur_stage: str,
        p_att: dict[str, Any],
        p_parsed: dict[str, Any],
    ) -> tuple[str, str]:
        """Strictly validate and durably record a completed Prototyper attempt."""
        from runweld.engine.task_terminal import append_task_timeline

        tdir = task_ref.task_dir
        tid = task_ref.task_id
        uid = task_ref.full_id

        resolved_art, art_err = self._resolve_strict_artifact_path(tdir, str(p_parsed["artifact"]))
        if art_err or resolved_art is None:
            raise RunweldError("invalid-prototype-artifact", art_err or "invalid prototyper artifact path")
        resolved_art_path = str(resolved_art)
        p_summary = str(p_parsed["summary"])

        if cur_stage == "prototype":
            proto_cmds: list[list[str]] = [
                ["prototype", "save", tid, f"--artifact={resolved_art_path}", f"--result={p_summary}"]
            ]
            apply_result(task_ref, p_att, proto_cmds)
        else:
            def _record_proto_artifact() -> None:
                with mutate_state(task_ref) as mst:
                    pb = mst["discovery"]["prototype"]
                    if pb.get("status") == "pending":
                        pb["status"] = "active"
                    pb["artifact"] = resolved_art_path
                    pb["result"] = p_summary
                    record_history(mst, "prototype.save", f"artifact={Path(resolved_art_path).name}")

            apply_result(task_ref, p_att, [], mutate=_record_proto_artifact)

        append_task_timeline(
            task_ref,
            {
                "kind": "prototyper.finished",
                "stage": cur_stage,
                "attempt_id": p_att["id"],
                "artifact": Path(resolved_art_path).name,
                "summary": p_summary,
                "msg": f"Prototype saved: {Path(resolved_art_path).name}",
            },
        )
        self._emit(
            "prototyper.finished",
            {
                "task_uid": uid,
                "task_id": tid,
                "artifact": resolved_art_path,
                "summary": p_summary,
            },
        )
        return resolved_art_path, p_summary

    async def _recover_pending_prep_workers(
        self,
        task_ref: TaskRef,
        st: dict[str, Any],
        cur_stage: str,
        *,
        scout_reports_collected: list[dict[str, Any]],
        cancel_event: asyncio.Event | None,
    ) -> tuple[list[str], str | None, dict[str, Any] | None, tuple[str, dict[str, Any] | None, bool] | None]:
        """Resume queued or unapplied Scout and Prototyper work before launching Planner."""
        from runweld.engine.supervisor import is_unstarted_dispatch
        from runweld.engine.worker import worker_result_path

        tdir = task_ref.task_dir
        attempts = db.list_attempts(task_ref.pk)
        recover_stopped = getattr(db, "can_recover_stopped_result", lambda _attempt: False)

        pending_scouts: dict[str, dict[str, Any] | None] = {}
        pending_protos: dict[str, dict[str, Any] | None] = {}
        for att in attempts:
            if att["stage"] != cur_stage or att.get("applied_at") or not att.get("assignment_json"):
                continue
            if is_unstarted_dispatch(att):
                continue
            if not (
                att["status"] in ("running", "done")
                or (
                    att["status"] == "stopped"
                    and recover_stopped(att)
                    and worker_result_path(task_ref, att["id"]).is_file()
                )
            ):
                continue
            if att["role"] == "scout":
                pending_scouts[attempt_assignment(att)["subkey"]] = att
            elif att["role"] == "prototyper":
                pending_protos[attempt_assignment(att)["subkey"]] = att

        request_id = os.environ.get("RUNWELD_SUPERVISOR_REQUEST", "")
        for ticket in tickets(task_ref.pk):
            if (
                ticket["attempt_id"] is not None or ticket["request_id"] != request_id
                or ticket["stage"] != cur_stage
            ):
                continue
            if ticket["role"] == "scout":
                pending_scouts.setdefault(ticket["subkey"], None)
            elif ticket["role"] == "prototyper":
                pending_protos.setdefault(ticket["subkey"].rsplit("-repair-", 1)[0], None)

        followup_parts: list[str] = []
        recovered_proto_art: str | None = None
        last_att: dict[str, Any] | None = None

        if pending_scouts:
            async def _recover_one_scout(base_subkey: str) -> tuple[dict[str, str], dict[str, Any], Any, dict[str, Any] | None]:
                s_label = re.sub(r"^scout-(?:\d+-)?", "", base_subkey) or base_subkey
                s_brief_path = tdir / "briefs" / f"brief-{base_subkey}.md"
                s_prompt = f"Recover scout `{s_label}`."
                s_focus = s_label
                if s_brief_path.is_file():
                    s_prompt = s_brief_path.read_text(encoding="utf-8", errors="replace")
                    m_focus = re.search(r"^- \*\*Focus:\*\*\s*(.+)$", s_prompt, re.M)
                    if m_focus:
                        s_focus = m_focus.group(1).strip()
                s_att, s_res, s_parsed = await self._run_structured_attempt(
                    task_ref,
                    st,
                    stage=cur_stage,
                    subkey=base_subkey,
                    role="scout",
                    schema_kind="scout",
                    prompt=s_prompt,
                    brief_path=s_brief_path if s_brief_path.is_file() else None,
                    validator=lambda d, r: validate_scout(d, raw_text=r),
                    read_only=False,
                    full_access=True,
                    cancel_event=cancel_event,
                )
                return {"label": s_label, "focus": s_focus}, s_att, s_res, s_parsed

            gathered = await asyncio.gather(
                *[_recover_one_scout(sk) for sk in pending_scouts],
                return_exceptions=True,
            )
            batch_reports, first_error, cancelled_exc = self._apply_scout_batch(
                task_ref,
                cur_stage,
                gathered,
                scout_reports_collected=scout_reports_collected,
                fallback_attempt=next(iter(pending_scouts.values())),
                cancel_event=cancel_event,
            )
            if cancelled_exc is not None:
                raise cancelled_exc
            if first_error is not None:
                return followup_parts, recovered_proto_art, first_error[1], first_error
            if batch_reports:
                followup_parts.append(_format_scout_batch_followup(batch_reports))

        if pending_protos:
            artifacts_dir = (tdir / "artifacts").resolve()
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            for base_subkey in pending_protos:
                st_now = load_state(task_ref)
                p_brief_path = tdir / "briefs" / f"brief-{base_subkey}.md"
                p_prompt = (
                    p_brief_path.read_text(encoding="utf-8", errors="replace")
                    if p_brief_path.is_file()
                    else f"Recover prototyper `{base_subkey}`."
                )

                def _proto_post_check(p_parsed: dict[str, Any], _before_head: str, _output_head: str) -> list[str]:
                    resolved_art, art_err = self._resolve_strict_artifact_path(tdir, p_parsed["artifact"])
                    if art_err or resolved_art is None:
                        return [art_err or "invalid prototyper artifact path"]
                    p_parsed["artifact"] = str(resolved_art)
                    return []

                p_att, p_res, p_parsed = await self._run_structured_attempt(
                    task_ref,
                    st_now,
                    stage=cur_stage,
                    subkey=base_subkey,
                    role="prototyper",
                    schema_kind="prototyper",
                    prompt=p_prompt,
                    brief_path=p_brief_path if p_brief_path.is_file() else None,
                    validator=lambda d, r: validate_prototyper(d, raw_text=r),
                    post_check=_proto_post_check,
                    read_only=False,
                    extra_add_dirs=[str(artifacts_dir)],
                    cancel_event=cancel_event,
                )
                last_att = p_att
                if p_res.stopped or (cancel_event is not None and cancel_event.is_set()):
                    return followup_parts, recovered_proto_art, p_att, ("Stopped", p_att, True)
                if not p_res.ok or p_parsed is None:
                    return followup_parts, recovered_proto_art, p_att, (p_res.error or "prototyper runner failed", p_att, False)
                resolved_art_path, p_summary = self._apply_prototyper_result(task_ref, cur_stage, p_att, p_parsed)
                recovered_proto_art = resolved_art_path
                notes_block = (
                    "\nNotes:\n" + "\n".join(f"- {n}" for n in p_parsed.get("notes") or [])
                    if p_parsed.get("notes")
                    else ""
                )
                followup_parts.append(
                    f"Prototyper created `{resolved_art_path}`.\n\n"
                    f"Summary: {p_summary}{notes_block}\n\n"
                    "Present the prototype to the human (`ask_human`) or finalize `spec.md`, `plan.md`, and `summary.md` (`ready_for_plan_gate`)."
                )

        return followup_parts, recovered_proto_art, last_att, None

    async def _drive_prep_step(
        self,
        task_ref: TaskRef,
        *,
        user_text: str | None = None,
        prep: bool = False,
        stage: str | None = None,
        request_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        internal_prompt: bool = False,
    ) -> dict[str, Any]:
        """Drive the reactive preparation loop (hot Planner + parallel RO Scouts + optional Prototyper)."""
        _ = prep
        eff_request_id = (request_id or os.environ.get("RUNWELD_SUPERVISOR_REQUEST") or "").strip()
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError(
                "task-closed",
                f"task `{task_ref.task_id}` is `{st['status']}` and cannot draft stages",
            )
        cur_stage = stage or st["stage"]
        if cur_stage not in ("clarify", "prototype", "plan", "spec"):
            raise RunweldError(
                "invalid-draft-stage",
                f"preparation only supports `clarify`, `prototype`, or `plan`, got `{cur_stage}`",
            )

        tree = task_worktree_path(task_ref, st)
        tdir = task_ref.task_dir
        tid = task_ref.task_id
        uid = task_ref.full_id

        scout_rounds = 0
        proto_spawns = 0
        scout_reports_collected: list[dict[str, Any]] = []
        prototype_artifact: str | None = None
        last_attempt: dict[str, Any] | None = None

        # Idempotent short-circuit (M1): if this supervisor request ALREADY completed and committed a terminal
        # prep turn, return the committed waiting state without replaying `--message` or re-running Planner.
        ps0 = self._planner_session(st)
        if eff_request_id and ps0.get("last_completed_request_id") == eff_request_id:
            latest_planner = next(
                (a for a in reversed(db.list_attempts(task_ref.pk)) if a["role"] == "planner" and a.get("applied_at")),
                None,
            )
            prior_parsed: dict[str, Any] = {}
            if latest_planner:
                try:
                    obj = json.loads(latest_planner.get("result_json") or "{}")
                    if isinstance(obj, dict):
                        prior_parsed = obj
                except ValueError:
                    pass
            readiness = plan_readiness(tdir, st) if st["stage"] == "plan" else None
            rev = readiness["revision"] if readiness else None
            open_qs = prior_parsed.get("questions") if isinstance(prior_parsed.get("questions"), list) else []
            if st["stage"] == "plan" and not open_qs:
                open_qs = list(readiness["open_questions"]) if readiness else []
            return {
                "ok": True,
                "stage": st["stage"],
                "reply": str(prior_parsed.get("reply") or ""),
                "ready_for_approval": bool(readiness and readiness["ready_for_approval"] and not open_qs),
                "action": prior_parsed.get("action"),
                "stage_action": prior_parsed.get("stage_action"),
                "questions": open_qs,
                "question_items": (
                    prior_parsed.get("question_items") if isinstance(prior_parsed.get("question_items"), list) else []
                ),
                "scout_reports": scout_reports_collected,
                "prototype_artifact": st["discovery"]["prototype"].get("artifact"),
                "revision": rev,
                "attempt": latest_planner,
                "error": None,
            }

        def _fail_turn(
            err_text: str,
            *,
            attempt_obj: dict[str, Any] | None = None,
            stopped: bool = False,
            stage_name: str = cur_stage,
        ) -> dict[str, Any]:
            self._emit("task.updated", {"task_uid": uid, "task_id": tid})
            return {
                "ok": False,
                "stage": stage_name,
                "reply": "",
                "ready_for_approval": False,
                "action": None,
                "stage_action": None,
                "questions": [],
                "question_items": [],
                "scout_reports": scout_reports_collected,
                "prototype_artifact": prototype_artifact,
                "revision": None,
                "attempt": attempt_obj,
                "error": err_text,
                "stopped": stopped,
            }

        already_recorded_msg = False
        try:
            raw_message = (user_text or "").strip()
            is_human_message = (
                not internal_prompt
                and bool(raw_message)
                and raw_message not in (
                    AUTO_PLAN_PROMPT,
                    AUTO_IMPORT_PLAN_PROMPT,
                    AUTO_PREP_PROMPT,
                )
            )
            st = self._ensure_stage_started(task_ref, st, cur_stage)
            cur_stage = st["stage"]

            # C2: Recover any pending unapplied Scout / Prototyper attempts BEFORE recording new
            # messages or launching Planner, so their assignment scope still matches cleanly!
            rec_parts, rec_proto_art, rec_att, rec_err = await self._recover_pending_prep_workers(
                task_ref,
                st,
                cur_stage,
                scout_reports_collected=scout_reports_collected,
                cancel_event=cancel_event,
            )
            if rec_att is not None:
                last_attempt = rec_att
            if rec_proto_art:
                prototype_artifact = rec_proto_art
                proto_spawns += 1
            if scout_reports_collected:
                scout_rounds += 1
            if rec_err is not None:
                err_msg, err_att, was_stopped = rec_err
                return _fail_turn(err_msg, attempt_obj=err_att, stopped=was_stopped, stage_name=cur_stage)

            st = load_state(task_ref)
            cur_stage = st["stage"]
            if is_human_message:
                st = self._save_prep_message(task_ref, st, cur_stage, raw_message, eff_request_id)
                already_recorded_msg = True
                cur_stage = st["stage"]

            if rec_parts:
                if is_human_message or (internal_prompt and raw_message):
                    followup_prompt = f"{raw_message}\n\n" + "\n\n".join(rec_parts)
                else:
                    followup_prompt = "\n\n".join(rec_parts)
            else:
                imp = (st.get("plan") or {}).get("imported")
                default_plan_prompt = (
                    AUTO_IMPORT_PLAN_PROMPT
                    if (cur_stage == "plan" and isinstance(imp, dict) and not imp.get("processed"))
                    else AUTO_PLAN_PROMPT
                )
                followup_prompt = raw_message or (default_plan_prompt if cur_stage == "plan" else AUTO_PREP_PROMPT)
            kn = load_project_knowledge(task_ref.project)
            knowledge_block = _knowledge_block(kn)

            for _step in range(MAX_PREP_LOOP_STEPS):
                if cancel_event is not None and cancel_event.is_set():
                    return _fail_turn("Stopped", attempt_obj=last_attempt, stopped=True, stage_name=cur_stage)

                st = load_state(task_ref)
                cur_stage = st["stage"]
                st = self._ensure_stage_started(task_ref, st, cur_stage)
                cur_stage = st["stage"]
                if cur_stage not in ("clarify", "prototype", "plan"):
                    break

                request_id = os.environ.get("RUNWELD_SUPERVISOR_REQUEST", "")
                queued_subkey = next((
                    ticket["subkey"] for ticket in tickets(task_ref.pk)
                    if ticket["attempt_id"] is None and ticket["request_id"] == request_id
                    and ticket["stage"] == cur_stage and ticket["role"] == "planner"
                ), "")
                subkey, turn_seq = self._next_prep_subkey(task_ref, cur_stage, queued_subkey)
                awaiting_result = self._awaiting_planner_result(task_ref, cur_stage)
                queued_messages = self._planner_session(st)["queued_messages"]
                if queued_messages and not (queued_subkey or awaiting_result):
                    with db.transaction():
                        for queued in queued_messages:
                            st = self._record_incoming_prep_message(
                                task_ref, st, cur_stage, queued["text"], request_id=queued["request_id"],
                            )
                        with mutate_state(task_ref) as mst:
                            ps = self._planner_session(mst)
                            ps["queued_messages"].clear()
                            mst["planner_session"] = ps
                    st = load_state(task_ref)
                    followup_prompt = "\n\n".join([*(queued["text"] for queued in queued_messages), followup_prompt])

                handoff_parts: list[str] = []
                durable_ctx = _format_durable_discovery_context(st)
                handoff_text = self._read_handoff_text(tdir)
                if handoff_text:
                    if is_state_synthesized_handoff(task_ref, st, handoff_text):
                        extra = str((st.get("handoff") or {}).get("extra_summary") or "").strip()
                        if extra and extra not in durable_ctx:
                            handoff_parts.append(f"## Handoff Summary\n\n{extra}")
                    else:
                        handoff_parts.append(f"## Handoff from previous context\n\n{handoff_text}")
                if durable_ctx:
                    handoff_parts.append(durable_ctx)
                scout_block = _load_scout_reports_block(tdir)
                if scout_block:
                    handoff_parts.append(scout_block)
                handoff_block = "\n\n".join(handoff_parts)

                guide_names = (
                    ("plan", "spec")
                    if cur_stage == "plan"
                    else (("clarify-bug",) if st["bug"] else ("clarify",))
                    if cur_stage == "clarify"
                    else ("prototype",)
                )
                guide_parts: list[str] = []
                for gname in guide_names:
                    try:
                        guide_parts.append(load_stage_guide(gname).strip())
                    except RunweldError:
                        pass
                stage_guide = "\n\n---\n\n".join(guide_parts)
                catalog = {
                    **(st.get("project_requirements") or {}),
                    "check_candidates": (st["run"].get("checks") or {}).get("phase", []),
                }
                available_skills = discover_skills(tree)
                skills_context_block = format_available_skills_block(available_skills, stage=cur_stage)
                project_context = (
                    f"{knowledge_block}\n\n## Project execution catalog\n\n"
                    f"```json\n{json.dumps(catalog, indent=2)}\n```\n\n"
                    "Scope `<task>/run.toml` to this task: keep every mandatory project check in `[checks].required`, "
                    "select the task-relevant commands in `[checks].full`, optionally add `[checks.phases]` and "
                    "`[checks.rationale]` hints using `[checks].phase` candidates (implementers pick and run local "
                    "checks covering their territory during Build), configure task-scoped `[requirements]` recipes "
                    "plus `[runtime]` (`setup`, `dev`, `url`, `e2e`) harness settings, and curate only Build+Review "
                    "skills into `[[skills]]` (never carry clarify-only or prototype-only skills into Build/Review). "
                    "Define observable outcomes in `plan.md` under `## Done` for `verifier` in Review. Keep the "
                    "summary's sections and list planned checks, selected requirements, selected skills, and gaps "
                    "under Checks."
                )
                if skills_context_block:
                    project_context = f"{project_context}\n\n{skills_context_block}"

                prompt = render_prompt(
                    "planner",
                    task_id=tid,
                    project=task_ref.project.key,
                    title=effective_task_title(st),
                    goal=st["goal"],
                    stage=cur_stage,
                    worktree=str(tree),
                    branch=st["branch"],
                    task_dir=str(tdir),
                    artifacts_dir=str(tdir / "artifacts"),
                    spec_file=str(tdir / "spec.md"),
                    plan_file=str(tdir / "plan.md"),
                    summary_file=str(tdir / "summary.md"),
                    run_file=str(tdir / TASK_RUN_FILENAME),
                    knowledge_block=project_context,
                    handoff_block=handoff_block,
                    stage_guide=stage_guide,
                    conversation_history="",
                    user_message=followup_prompt,
                    output_instructions=format_output_schema("planner_turn", stage=cur_stage, is_bug=bool(st["bug"])),
                )

                def _has_real_plan_file() -> bool:
                    path = tdir / "plan.md"
                    if not path.is_file():
                        return False
                    content = path.read_text(encoding="utf-8", errors="replace")
                    return bool(content.strip()) and not _is_placeholder_plan(content)

                def draft_commands(parsed_obj: dict[str, Any], _cur_stage: str = cur_stage) -> list[list[str]]:
                    if _cur_stage != "plan":
                        return []
                    path = tdir / "plan.md"
                    if not path.is_file():
                        return []
                    if parsed_obj["stage_action"] == "ready" or _has_real_plan_file():
                        return [["plan", "compile", tid]]
                    return []

                def _ensure_no_spec_file(parsed_obj: dict[str, Any], _st: dict[str, Any] = st) -> None:
                    if not parsed_obj.get("no_spec_changes"):
                        return
                    spec_path = tdir / "spec.md"
                    spec_text = spec_path.read_text(encoding="utf-8", errors="replace") if spec_path.is_file() else ""
                    if not spec_text.strip() or _is_placeholder_spec(spec_text):
                        reason = (parsed_obj.get("settled") or "No lasting product rules change.").strip()
                        atomic_write_text(spec_path, f"# {_st['goal']}\n\n## Why\n{reason}\n\n## Spec\nnone\n")

                def _post_check(
                    parsed_obj: dict[str, Any],
                    _before_head: str,
                    _output_head: str,
                    _cur_stage: str = cur_stage,
                    _st: dict[str, Any] = st,
                ) -> list[str]:
                    errors: list[str] = []
                    if parsed_obj.get("artifact"):
                        resolved = self._resolve_optional_artifact(task_ref, tree, parsed_obj["artifact"])
                        if resolved is None:
                            errors.append(
                                f"artifact file `{parsed_obj['artifact']}` does not exist on disk; create it or fix the path"
                            )
                        else:
                            parsed_obj["artifact"] = resolved

                    act = parsed_obj["action"]
                    if act in ("spawn_scouts", "spawn_prototyper"):
                        return errors

                    if act == "ready_for_plan_gate" or parsed_obj["stage_action"] == "ready":
                        # m2: Never silently wipe unanswered open questions in clarify/prototype/plan!
                        if _cur_stage in ("clarify", "prototype"):
                            active_bucket = (
                                _st["discovery"]["bug"]
                                if (_cur_stage == "clarify" and _st["bug"])
                                else (_st["discovery"]["clarify"] if _cur_stage == "clarify" else _st["discovery"]["prototype"])
                            )
                            if has_open_questions(active_bucket):
                                errors.append(
                                    f"cannot advance to `ready_for_plan_gate` while open `{_cur_stage}` questions "
                                    "remain unanswered; wait for the human's reply via `ask_human`"
                                )
                                return errors
                        elif _cur_stage == "plan" and has_open_questions(_st["plan"]):
                            errors.append(
                                "cannot advance to `ready_for_plan_gate` while open `plan` questions "
                                "remain unanswered; wait for the human's reply via `ask_human`"
                            )
                            return errors

                        # Bug safety invariant: NEVER advance past clarify without verified repro_command + existing red-test artifact.
                        if _st["bug"] and _cur_stage == "clarify":
                            eff_cmd = parsed_obj.get("repro_command") or _st["discovery"]["bug"].get("command")
                            eff_art = parsed_obj.get("artifact") or _st["discovery"]["bug"].get("artifact")
                            if not eff_cmd or not eff_art or not Path(str(eff_art)).is_file():
                                errors.append(
                                    "bug task cannot advance past `clarify` without both a non-empty "
                                    "`repro_command` and an existing failing red-test `artifact` file"
                                )
                                return errors

                        _ensure_no_spec_file(parsed_obj)
                        if _cur_stage == "plan":
                            commands = draft_commands(parsed_obj)
                            if not commands:
                                errors.append(f"stage_action is 'ready' but `{tdir / 'plan.md'}` does not exist")
                            else:
                                class DraftChecked(Exception):
                                    pass

                                try:
                                    with db.transaction():
                                        run_commands(task_ref, commands)
                                        raise DraftChecked()
                                except DraftChecked:
                                    pass
                                except RunweldError as exc:
                                    errors.append(f"runweld plan compile failed: {exc.message}")
                            try:
                                _validate_summary(tdir / "summary.md")
                            except RunweldError as exc:
                                errors.append(exc.message)
                        elif _has_real_plan_file():
                            # Planner drafted plan.md directly from clarify/prototype — validate spec, plan, and summary now.
                            try:
                                _validate_task_spec(tree, tdir / "spec.md", _st["base"])
                            except RunweldError as exc:
                                errors.append(f"spec validation failed: {exc.message}")
                            try:
                                parse_plan_markdown((tdir / "plan.md").read_text(encoding="utf-8"))
                            except RunweldError as exc:
                                errors.append(f"plan validation failed: {exc.message}")
                            try:
                                _validate_summary(tdir / "summary.md")
                            except RunweldError as exc:
                                errors.append(exc.message)
                        if not errors and (_cur_stage == "plan" or _has_real_plan_file()):
                            try:
                                draft_run, _ = read_task_run_toml(tdir, fallback=_st["run"], allow_pending=False)
                                require_task_workspace(_st, draft_run)
                                draft_plan = parse_plan_markdown((tdir / "plan.md").read_text(encoding="utf-8"))
                                errors.extend(run_contract_problems(tree, _st, draft_run, draft_plan))
                            except RunweldError as exc:
                                errors.append(exc.message)
                        return errors

                    # ask_human in `plan`: still compile non-placeholder plan.md if present.
                    if _cur_stage == "plan":
                        _ensure_no_spec_file(parsed_obj)
                        commands = draft_commands(parsed_obj)
                        if commands:
                            class DraftChecked(Exception):
                                pass

                            try:
                                with db.transaction():
                                    run_commands(task_ref, commands)
                                    raise DraftChecked()
                            except DraftChecked:
                                pass
                            except RunweldError as exc:
                                errors.append(f"runweld plan compile failed: {exc.message}")
                    return errors

                planner_brief_path = tdir / "briefs" / f"brief-{subkey}.md"
                if queued_subkey or (awaiting_result and planner_brief_path.is_file()):
                    try:
                        prompt = read_task_text(planner_brief_path, direct=True)
                    except (OSError, UnicodeError) as exc:
                        raise RunweldError("planner-brief-unavailable", f"Cannot recover Planner brief {planner_brief_path}") from exc
                    if not prompt.strip():
                        raise RunweldError("planner-brief-unavailable", f"Planner brief is empty: {planner_brief_path}")
                else:
                    atomic_write_text(planner_brief_path, prompt)
                attempt, res, parsed = await self._run_structured_attempt(
                    task_ref,
                    st,
                    stage=cur_stage,
                    subkey=subkey,
                    role="planner",
                    schema_kind="planner_turn",
                    prompt=prompt,
                    brief_path=planner_brief_path,
                    validator=lambda d, r, _st=st, _cs=cur_stage: validate_planner_turn(
                        d, stage=_cs, is_bug=bool(_st["bug"]), raw_text=r
                    ),
                    post_check=_post_check,
                    read_only=False,
                    resume_session=None,
                    cancel_event=cancel_event,
                )
                last_attempt = attempt

                if res.stopped or (cancel_event is not None and cancel_event.is_set()):
                    return _fail_turn("Stopped", attempt_obj=attempt, stopped=True, stage_name=cur_stage)

                if not res.ok or parsed is None:
                    err_text = res.error or "planner runner failed"
                    return _fail_turn(err_text, attempt_obj=attempt, stage_name=cur_stage)

                def _apply_planner_title(mst: dict[str, Any], parsed_obj: dict[str, Any]) -> None:
                    raw_title = parsed_obj.get("title")
                    if isinstance(raw_title, str) and raw_title.strip():
                        new_title = validate_task_title(raw_title, field="title")
                        if mst.get("title") != new_title:
                            mst["title"] = new_title
                            record_history(mst, "task.title", new_title)

                def _record_planner_session(
                    target_stage: str | None = None,
                    *,
                    mark_completed: bool = False,
                    _attempt: dict[str, Any] = attempt,
                    _parsed: dict[str, Any] = parsed,
                ) -> None:
                    sid = str(_attempt.get("session_id") or "")
                    with mutate_state(task_ref) as mst:
                        _apply_planner_title(mst, _parsed)
                        ps = self._planner_session(mst)
                        ps["stage"] = target_stage or mst["stage"]
                        if sid:
                            ps["session_id"] = sid
                        if mark_completed and eff_request_id:
                            ps["last_completed_request_id"] = eff_request_id
                        mst["planner_session"] = ps

                action = parsed["action"]

                # ----------------------------------------------------------
                # Action 1: spawn_scouts (parallel read-only reconnaissance)
                # ----------------------------------------------------------
                if action == "spawn_scouts":
                    st_now = load_state(task_ref)
                    run_cfg, _src, _drifted = effective_task_run(tdir, st_now)
                    require_executor_selection(st_now, run_cfg)
                    apply_result(task_ref, attempt, [], mutate=_record_planner_session)
                    if scout_rounds >= MAX_SCOUT_ROUNDS_PER_TURN:
                        followup_prompt = (
                            "Scout reconnaissance is complete for this turn. Proceed with the gathered findings: "
                            "ask the human concise questions (`ask_human`), request a throwaway prototype "
                            "(`spawn_prototyper`), or author `spec.md`, `plan.md`, and `summary.md` (`ready_for_plan_gate`)."
                        )
                        continue

                    scout_rounds += 1
                    scout_exec = _fmt_exec(resolve_role_executor(run_cfg, "scout"))
                    scout_role_guide = load_role_guide("scout")

                    async def _run_one_scout(
                        scout_spec: dict[str, str],
                        _turn_seq: int = turn_seq,
                        _scout_exec: str = scout_exec,
                        _st_now: dict[str, Any] = st_now,
                        _scout_role_guide: str = scout_role_guide,
                        _cur_stage: str = cur_stage,
                    ) -> tuple[dict[str, str], dict[str, Any], Any, dict[str, Any] | None]:
                        s_label = scout_spec["label"]
                        s_subkey = f"scout-{_turn_seq}-{s_label}"
                        s_prompt = render_prompt(
                            "scout",
                            task_id=tid,
                            label=s_label,
                            executor=_scout_exec,
                            goal=_st_now["goal"],
                            focus=scout_spec["focus"],
                            worktree=str(tree),
                            branch=_st_now["branch"],
                            knowledge_block=knowledge_block,
                            scout_prompt=scout_spec["prompt"],
                            output_instructions=format_output_schema("scout"),
                            role_guide=_scout_role_guide,
                        )
                        s_brief_path = tdir / "briefs" / f"brief-{s_subkey}.md"
                        atomic_write_text(s_brief_path, s_prompt)
                        s_att, s_res, s_parsed = await self._run_structured_attempt(
                            task_ref,
                            _st_now,
                            stage=_cur_stage,
                            subkey=s_subkey,
                            role="scout",
                            schema_kind="scout",
                            prompt=s_prompt,
                            brief_path=s_brief_path,
                            validator=lambda d, r: validate_scout(d, raw_text=r),
                            read_only=False,
                            full_access=True,
                            cancel_event=cancel_event,
                        )
                        return scout_spec, s_att, s_res, s_parsed

                    gathered = await asyncio.gather(
                        *[_run_one_scout(spec) for spec in parsed["scouts"]],
                        return_exceptions=True,
                    )

                    batch_reports, first_error, cancelled_exc = self._apply_scout_batch(
                        task_ref,
                        cur_stage,
                        gathered,
                        scout_reports_collected=scout_reports_collected,
                        fallback_attempt=last_attempt,
                        cancel_event=cancel_event,
                    )
                    if cancelled_exc is not None:
                        raise cancelled_exc
                    if first_error is not None:
                        err_msg, err_att, was_stopped = first_error
                        return _fail_turn(err_msg, attempt_obj=err_att, stopped=was_stopped, stage_name=cur_stage)

                    followup_prompt = _format_scout_batch_followup(batch_reports)
                    continue

                # ----------------------------------------------------------
                # Action 2: spawn_prototyper (throwaway UI/logic artifact)
                # ----------------------------------------------------------
                if action == "spawn_prototyper":
                    st_now = load_state(task_ref)
                    run_cfg, _src, _drifted = effective_task_run(tdir, st_now)
                    require_executor_selection(st_now, run_cfg)
                    apply_result(task_ref, attempt, [], mutate=_record_planner_session)
                    if proto_spawns >= MAX_PROTOTYPE_SPAWNS_PER_TURN:
                        followup_prompt = (
                            "Prototype generation is complete for this turn. Review the existing prototype artifact "
                            "and either ask the human for feedback (`ask_human`) or finalize the plan (`ready_for_plan_gate`)."
                        )
                        continue

                    proto_spawns += 1
                    proto_exec = _fmt_exec(resolve_role_executor(run_cfg, "prototyper"))
                    proto_spec = parsed["prototyper"]
                    assert isinstance(proto_spec, dict)
                    artifacts_dir = (tdir / "artifacts").resolve()
                    artifacts_dir.mkdir(parents=True, exist_ok=True)
                    p_kind = str(proto_spec.get("kind") or "ui")
                    suggested_name = proto_spec.get("artifact_name") or (
                        "preview.html" if p_kind == "ui" else "prototype.md"
                    )
                    proto_available_skills = discover_skills(tree)
                    proto_skills = resolve_requested_skills(proto_spec.get("skills"), proto_available_skills)
                    p_prompt = render_prompt(
                        "prototyper",
                        task_id=tid,
                        kind=p_kind,
                        executor=proto_exec,
                        goal=st_now["goal"],
                        worktree=str(tree),
                        branch=st_now["branch"],
                        artifacts_dir=str(artifacts_dir),
                        artifact_name=suggested_name,
                        prototype_brief=proto_spec["brief"],
                        knowledge_block=knowledge_block,
                        skills_block=format_task_skills_block(proto_skills, role="prototyper"),
                        output_instructions=format_output_schema("prototyper"),
                        role_guide=load_role_guide("prototyper"),
                    )

                    def _proto_post_check(p_parsed: dict[str, Any], _before_head: str, _output_head: str) -> list[str]:
                        resolved_art, art_err = self._resolve_strict_artifact_path(tdir, p_parsed["artifact"])
                        if art_err or resolved_art is None:
                            return [art_err or "invalid prototyper artifact path"]
                        p_parsed["artifact"] = str(resolved_art)
                        return []

                    p_subkey = f"prototyper-{turn_seq}"
                    p_brief_path = tdir / "briefs" / f"brief-{p_subkey}.md"
                    atomic_write_text(p_brief_path, p_prompt)

                    p_att, p_res, p_parsed = await self._run_structured_attempt(
                        task_ref,
                        st_now,
                        stage=cur_stage,
                        subkey=p_subkey,
                        role="prototyper",
                        schema_kind="prototyper",
                        prompt=p_prompt,
                        brief_path=p_brief_path,
                        validator=lambda d, r: validate_prototyper(d, raw_text=r),
                        post_check=_proto_post_check,
                        read_only=False,
                        extra_add_dirs=[str(artifacts_dir)],
                        cancel_event=cancel_event,
                    )
                    last_attempt = p_att
                    if p_res.stopped or (cancel_event is not None and cancel_event.is_set()):
                        return _fail_turn("Stopped", attempt_obj=p_att, stopped=True, stage_name=cur_stage)
                    if not p_res.ok or p_parsed is None:
                        return _fail_turn(
                            p_res.error or "prototyper runner failed",
                            attempt_obj=p_att,
                            stage_name=cur_stage,
                        )

                    resolved_art_path, p_summary = self._apply_prototyper_result(task_ref, cur_stage, p_att, p_parsed)
                    prototype_artifact = resolved_art_path
                    notes_block = (
                        "\nNotes:\n" + "\n".join(f"- {n}" for n in p_parsed.get("notes") or [])
                        if p_parsed.get("notes")
                        else ""
                    )
                    followup_prompt = (
                        f"Prototyper created `{resolved_art_path}`.\n\n"
                        f"Summary: {p_summary}{notes_block}\n\n"
                        "Present the prototype to the human (`ask_human`) or finalize `spec.md`, `plan.md`, and `summary.md` (`ready_for_plan_gate`)."
                    )
                    continue

                # ----------------------------------------------------------
                # Action 3: ask_human (persist structured questions & park)
                # ----------------------------------------------------------
                if action == "ask_human":
                    save_cmds: list[list[str]] = []
                    if cur_stage in ("clarify", "prototype"):
                        prefix = (
                            ["clarify", "bug", "save", tid]
                            if (cur_stage == "clarify" and st["bug"])
                            else (["clarify", "save", tid] if cur_stage == "clarify" else ["prototype", "save", tid])
                        )
                        q_items = list(parsed.get("question_items") or [])
                        for idx, q_item in enumerate(q_items):
                            cmd = [*prefix, f"--question={q_item['question']}"]
                            if q_item.get("context"):
                                cmd.append(f"--context={q_item['context']}")
                            for opt in q_item.get("options") or []:
                                cmd.append(f"--option={opt}")
                            if idx == 0 and parsed.get("settled"):
                                cmd.append(f"--result={parsed['settled']}")
                            if idx == 0 and cur_stage == "prototype" and parsed.get("artifact"):
                                cmd.append(f"--artifact={parsed['artifact']}")
                            save_cmds.append(cmd)
                        if not q_items:
                            extra_cmd = list(prefix)
                            has_flag = False
                            if parsed.get("settled"):
                                extra_cmd.append(f"--result={parsed['settled']}")
                                has_flag = True
                            if cur_stage == "prototype" and parsed.get("artifact"):
                                extra_cmd.append(f"--artifact={parsed['artifact']}")
                                has_flag = True
                            if has_flag:
                                save_cmds.append(extra_cmd)
                    else:
                        save_cmds = draft_commands(parsed)

                    def _mutate_ask(_cur_stage: str = cur_stage, _parsed: dict[str, Any] = parsed) -> None:
                        _record_planner_session(mark_completed=True)
                        with mutate_state(task_ref) as mst:
                            if _cur_stage == "clarify" and mst["bug"]:
                                if _parsed.get("repro_command"):
                                    mst["discovery"]["bug"]["command"] = _parsed["repro_command"]
                                if _parsed.get("artifact"):
                                    mst["discovery"]["bug"]["artifact"] = _parsed["artifact"]
                            if _parsed.get("no_spec_changes") and _parsed.get("settled"):
                                mst["spec"]["none_reason"] = _parsed["settled"]
                            if _cur_stage == "plan":
                                mst["plan"].setdefault("qa", [])
                                mst["plan"]["questions"] = [
                                    {
                                        "question": qi["question"],
                                        **({"context": qi["context"]} if qi.get("context") else {}),
                                        **({"options": list(qi["options"])} if qi.get("options") else {}),
                                    }
                                    for qi in (_parsed.get("question_items") or [])
                                    if isinstance(qi, dict) and qi.get("question")
                                ]
                                mst["plan"]["ready_for_approval"] = False

                    apply_result(task_ref, attempt, save_cmds, mutate=_mutate_ask)

                    st_after = load_state(task_ref)
                    ready_for_approval = False
                    revision: str | None = None

                    self._emit("task.updated", {"task_uid": uid, "task_id": tid})
                    return {
                        "ok": True,
                        "stage": st_after["stage"],
                        "reply": parsed["reply"],
                        "ready_for_approval": ready_for_approval,
                        "action": action,
                        "stage_action": parsed["stage_action"],
                        "questions": parsed["questions"],
                        "question_items": parsed["question_items"],
                        "scout_reports": scout_reports_collected,
                        "prototype_artifact": prototype_artifact or parsed.get("artifact"),
                        "revision": revision,
                        "attempt": attempt,
                        "error": None,
                    }

                # ----------------------------------------------------------
                # Action 4: ready_for_plan_gate (validate, run baseline preflight, & park at Iron Gate #1)
                # ----------------------------------------------------------
                if cur_stage == "plan":
                    def _mutate_plan_ready(_parsed: dict[str, Any] = parsed) -> None:
                        _record_planner_session("plan", mark_completed=False)
                        with mutate_state(task_ref) as mst:
                            if _parsed.get("no_spec_changes") and _parsed.get("settled"):
                                mst["spec"]["none_reason"] = _parsed["settled"]
                            mst["plan"]["questions"] = []
                            if isinstance(mst["plan"].get("imported"), dict):
                                mst["plan"]["imported"]["processed"] = True
                                clarify = mst["discovery"]["clarify"]
                                if not mst["bug"] and clarify["status"] != "done":
                                    clarify["status"] = "done"
                                    clarify["result"] = (_parsed.get("settled") or _parsed["reply"]).strip()
                            mst["plan"]["ready_for_approval"] = True

                    apply_result(task_ref, attempt, draft_commands(parsed), mutate=_mutate_plan_ready)
                    bl_res = await self._run_baseline_preflight(task_ref, cancel_event=cancel_event)
                    if bl_res.get("stopped") or (cancel_event is not None and cancel_event.is_set()):
                        return _fail_turn("Stopped", attempt_obj=attempt, stopped=True, stage_name="plan")
                    if bl_res["outcome"] == "config_error":
                        st_bl = load_state(task_ref)
                        repairs = int((st_bl["plan"].get("baseline") or {}).get("repair_attempts") or 0)
                        if repairs < MAX_BASELINE_PLANNER_REPAIRS:
                            with mutate_state(task_ref) as mst:
                                bl_obj = mst["plan"].get("baseline")
                                if isinstance(bl_obj, dict):
                                    bl_obj["repair_attempts"] = repairs + 1
                            followup_prompt = format_baseline_planner_repair_prompt(
                                task_ref, bl_res["config_error_steps"]
                            )
                            continue
                        self._notify_baseline_failure(task_ref, bl_res["baseline"], repairs_exhausted=True)
                    elif bl_res["outcome"] != "passed":
                        self._notify_baseline_failure(task_ref, bl_res["baseline"], repairs_exhausted=False)

                    _record_planner_session("plan", mark_completed=True)
                    st_after = load_state(task_ref)
                    revision = compute_live_plan_revision(tdir, st_after)
                    ready_for_approval = bool(revision)
                    self._emit("task.updated", {"task_uid": uid, "task_id": tid})
                    return {
                        "ok": True,
                        "stage": "plan",
                        "reply": parsed["reply"],
                        "ready_for_approval": ready_for_approval,
                        "action": action,
                        "stage_action": parsed["stage_action"],
                        "questions": parsed["questions"],
                        "question_items": parsed["question_items"],
                        "scout_reports": scout_reports_collected,
                        "prototype_artifact": prototype_artifact or st_after["discovery"]["prototype"].get("artifact"),
                        "revision": revision,
                        "baseline": bl_res["baseline"],
                        "attempt": attempt,
                        "error": None,
                    }

                # Transitioning from `clarify` or `prototype` into `plan` (NEVER self-approving Iron Gate #1!)
                has_ready_plan_on_disk = _has_real_plan_file() and (tdir / "summary.md").is_file()

                def _transition_prep_to_plan(
                    _cur_stage: str = cur_stage,
                    _parsed: dict[str, Any] = parsed,
                    _has_ready_plan: bool = has_ready_plan_on_disk,
                    _attempt: dict[str, Any] = attempt,
                ) -> None:
                    with mutate_state(task_ref) as mst:
                        _apply_planner_title(mst, _parsed)
                        settled_text = (_parsed.get("settled") or _parsed["reply"]).strip()
                        if _cur_stage == "clarify":
                            if mst["bug"]:
                                bug = mst["discovery"]["bug"]
                                bug["command"] = _parsed.get("repro_command") or bug.get("command")
                                bug["artifact"] = _parsed.get("artifact") or bug.get("artifact")
                                bug["result"] = settled_text
                                bug["questions"] = []
                                bug["status"] = "done"
                            else:
                                cl = mst["discovery"]["clarify"]
                                cl["result"] = settled_text
                                cl["questions"] = []
                                cl["status"] = "done"
                                pr = mst["discovery"]["prototype"]
                                if pr["status"] in ("pending", "active"):
                                    if pr.get("artifact"):
                                        pr["status"] = "done"
                                    else:
                                        pr["status"] = "skipped"
                                        pr["reason"] = "proceeding directly to plan"
                                        pr["skipped_by"] = "planner"
                                        pr["skipped_words"] = "proceeding directly to plan"
                        elif _cur_stage == "prototype":
                            pr = mst["discovery"]["prototype"]
                            if _parsed.get("artifact"):
                                pr["artifact"] = _parsed["artifact"]
                            pr["questions"] = []
                            if pr.get("artifact"):
                                pr["result"] = settled_text
                                pr["status"] = "done"
                            else:
                                pr["status"] = "skipped"
                                pr["reason"] = settled_text
                                pr["skipped_by"] = "planner"
                                pr["skipped_words"] = "proceeding to plan"
                        transition(mst, "plan", action="prep.ready", detail=f"{_cur_stage} -> plan")
                        if _parsed.get("no_spec_changes") and _parsed.get("settled"):
                            mst["spec"]["none_reason"] = _parsed["settled"]
                        mst["plan"]["questions"] = []
                        mst["plan"]["ready_for_approval"] = bool(_has_ready_plan)
                        ps = self._planner_session(mst)
                        ps["stage"] = "plan"
                        if _attempt.get("session_id"):
                            ps["session_id"] = str(_attempt["session_id"])
                        mst["planner_session"] = ps
                    if _has_ready_plan:
                        run_commands(task_ref, [["plan", "compile", tid]])
                    else:
                        run_commands(task_ref, [["plan", "start", tid]])

                apply_result(task_ref, attempt, [], mutate=_transition_prep_to_plan)

                if has_ready_plan_on_disk:
                    bl_res = await self._run_baseline_preflight(task_ref, cancel_event=cancel_event)
                    if bl_res.get("stopped") or (cancel_event is not None and cancel_event.is_set()):
                        return _fail_turn("Stopped", attempt_obj=attempt, stopped=True, stage_name="plan")
                    if bl_res["outcome"] == "config_error":
                        st_bl = load_state(task_ref)
                        repairs = int((st_bl["plan"].get("baseline") or {}).get("repair_attempts") or 0)
                        if repairs < MAX_BASELINE_PLANNER_REPAIRS:
                            with mutate_state(task_ref) as mst:
                                bl_obj = mst["plan"].get("baseline")
                                if isinstance(bl_obj, dict):
                                    bl_obj["repair_attempts"] = repairs + 1
                            followup_prompt = format_baseline_planner_repair_prompt(
                                task_ref, bl_res["config_error_steps"]
                            )
                            continue
                        self._notify_baseline_failure(task_ref, bl_res["baseline"], repairs_exhausted=True)
                    elif bl_res["outcome"] != "passed":
                        self._notify_baseline_failure(task_ref, bl_res["baseline"], repairs_exhausted=False)

                    _record_planner_session("plan", mark_completed=True)
                    st_after = load_state(task_ref)
                    revision = compute_live_plan_revision(tdir, st_after)
                    self._emit("task.updated", {"task_uid": uid, "task_id": tid})
                    return {
                        "ok": True,
                        "stage": "plan",
                        "reply": parsed["reply"],
                        "ready_for_approval": bool(revision),
                        "action": action,
                        "stage_action": parsed["stage_action"],
                        "questions": [],
                        "question_items": [],
                        "scout_reports": scout_reports_collected,
                        "prototype_artifact": prototype_artifact or st_after["discovery"]["prototype"].get("artifact"),
                        "revision": revision,
                        "baseline": bl_res["baseline"],
                        "attempt": attempt,
                        "error": None,
                    }

                # Discovery transitioned cleanly to `plan` — immediately let the hot Planner draft spec+plan+summary.
                followup_prompt = AUTO_PLAN_PROMPT
                continue

            return _fail_turn(
                "preparation loop reached step limit without settling",
                attempt_obj=last_attempt,
                stage_name=cur_stage,
            )
        except RunweldError as exc:
            if exc.code == "executor-selection-required":
                if is_human_message and not already_recorded_msg:
                    st = load_state(task_ref)
                    self._save_prep_message(task_ref, st, st["stage"], raw_message, eff_request_id)
                raise
            detail = f"{exc.message}\n\nFix: {exc.fix}" if exc.fix else exc.message
            return _fail_turn(detail, attempt_obj=last_attempt, stage_name=cur_stage)
        except Exception as exc:
            return _fail_turn(str(exc) or exc.__class__.__name__, attempt_obj=last_attempt, stage_name=cur_stage)
        finally:
            self._emit("task.updated", {"task_uid": uid, "task_id": tid})

    async def _draft_stage_turn(
        self,
        task_ref: TaskRef,
        user_text: str,
        *,
        stage: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Compatibility entry point delegating unified plan drafting to `_drive_prep_step`."""
        return await self._drive_prep_step(
            task_ref,
            user_text=user_text,
            prep=True,
            stage=stage,
            cancel_event=cancel_event,
        )

    async def generate_handoff(
        self,
        task_ref: TaskRef,
        *,
        from_stage: str | None = None,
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
            from_stage=from_stage,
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
            next_stage = "plan" if st["discovery"]["prototype"]["status"] == "skipped" else "prototype"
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
                res_txt = reason or st["discovery"]["bug"].get("result") or words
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
                if do_handoff:
                    handoff_res = await self.generate_handoff(
                        task_ref,
                        from_stage=stage,
                        to_stage=cli_res.get("stage") or next_stage,
                        reason="stage-transition",
                    )
                    if not handoff_res["ok"]:
                        raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
            else:
                if st["discovery"]["clarify"]["status"] == "pending":
                    await self._run_cli(["clarify", "start", tid], cwd=tree, env_extra=env)
                    st = load_state(task_ref)
                res_txt = reason or st["discovery"]["clarify"].get("result") or words
                _c, out, _e = await self._run_cli(
                    ["clarify", "done", tid, "--result", res_txt, "--by", by, "--words", words, "--json"],
                    cwd=tree,
                    env_extra=env,
                )
                cli_res = json.loads(out) if out.strip() else {}
                if do_handoff:
                    handoff_res = await self.generate_handoff(
                        task_ref,
                        from_stage=stage,
                        to_stage=cli_res.get("stage") or next_stage,
                        reason="stage-transition",
                    )
                    if not handoff_res["ok"]:
                        raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
        elif stage == "prototype":
            if st["discovery"]["prototype"]["status"] == "pending":
                await self._run_cli(["prototype", "start", tid], cwd=tree, env_extra=env)
                st = load_state(task_ref)
            art = artifact or st["discovery"]["prototype"].get("artifact")
            res_txt = reason or st["discovery"]["prototype"].get("result") or words
            args = ["prototype", "done", tid, "--result", res_txt, "--by", by, "--words", words, "--json"]
            if art:
                args.extend(["--artifact", art])
            _c, out, _e = await self._run_cli(args, cwd=tree, env_extra=env)
            cli_res = json.loads(out) if out.strip() else {}
            if do_handoff:
                handoff_res = await self.generate_handoff(
                    task_ref,
                    from_stage=stage,
                    to_stage=cli_res.get("stage") or "plan",
                    reason="stage-transition",
                )
                if not handoff_res["ok"]:
                    raise RunweldError("handoff-failed", handoff_res.get("error") or "handoff failed")
        elif stage in ("plan", "spec"):
            rev = str(revision or "").strip()
            if not rev:
                raise RunweldError(
                    "missing-revision",
                    "approving `plan` requires `--revision <REV>` from the reviewed plan so stale edits cannot be approved silently",
                    f"run `runweld plan review {tid}` and pass `--revision <REV>`",
                )
            _c, out, _e = await self._run_cli(
                ["plan", "approve", tid, "--revision", rev, "--by", by, "--words", words, "--json"],
                cwd=tree,
                env_extra=env,
            )
            cli_res = json.loads(out) if out.strip() else {}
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
        """Skip the optional prototype stage with explicit human attribution."""
        st = load_state(task_ref)
        if st["status"] != "active":
            raise RunweldError("task-closed", f"task `{task_ref.task_id}` is `{st['status']}`")
        stage = st["stage"]
        tid = task_ref.task_id
        if stage != "prototype":
            raise RunweldError(
                "not-skippable",
                f"stage `{stage}` cannot be skipped",
                f"only Prototype can be skipped; run `runweld next {tid}` for the current stage",
            )
        tree = task_worktree_path(task_ref, st)
        env = self._runner_env(task_ref, st)
        clean_by = (by or "").strip() or "Human"
        clean_words = (words or "").strip() or (reason or "").strip() or "Skipped"
        clean_reason = (reason or "").strip() or clean_words

        _c, out, _e = await self._run_cli(
            ["prototype", "skip", tid, "--by", clean_by, "--words", clean_words, "--reason", clean_reason, "--json"],
            cwd=tree,
            env_extra=env,
        )

        cli_res = json.loads(out) if out.strip() else {}
        after_st = load_state(task_ref)
        with mutate_state(task_ref) as mst:
            cur_ps = self._planner_session(mst)
            cur_ps["stage"] = after_st["stage"]
            cur_ps["session_id"] = ""
            cur_ps["reset_count"] = int(cur_ps.get("reset_count") or 0) + 1
            mst["planner_session"] = cur_ps

        handoff_path = task_ref.task_dir / "handoff.md"
        if handoff_path.is_file():
            existing_text = handoff_path.read_text(encoding="utf-8", errors="replace").strip()
            if existing_text and is_state_synthesized_handoff(task_ref, after_st, existing_text):
                await self.generate_handoff(
                    task_ref,
                    from_stage=stage,
                    to_stage=after_st["stage"],
                    reason="stage-skip",
                )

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

    def _plan_ready_for_human(self, task_ref: TaskRef, st: dict[str, Any]) -> bool:
        return bool(plan_readiness(task_ref.task_dir, st)["ready_for_approval"])
