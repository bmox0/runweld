"""Spec/Plan drafting, stage transitions, handoff generation, and human responses."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from runweld.core.io import atomic_write_text, sha256_text
from runweld.core.models import TaskRef
from runweld.core.structured import format_output_schema, validate_planner_turn
from runweld.engine.handoff import (
    _format_durable_discovery_context,
    _knowledge_block,
    _normalize_planner_session,
    write_durable_handoff,
)
from runweld.engine.results import apply_result, run_commands
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.guides.loader import load_stage_guide
from runweld.prompts import render_prompt
from runweld.state import db
from runweld.state.store import (
    TASK_RUN_FILENAME,
    load_state,
    mutate_state,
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


class DraftingStageMixin:
    """Mixin for spec/plan drafting turns, human stage approvals/skips, handoffs, and readiness checks."""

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

            def draft_commands(parsed: dict[str, Any]) -> list[list[str]]:
                path = tdir / f"{cur_stage}.md"
                if not path.is_file():
                    return []
                content = path.read_text(encoding="utf-8", errors="replace")
                if cur_stage == "spec":
                    placeholder = "<!-- Write `none` if no product rules change" in content
                    command = "check"
                else:
                    placeholder = "<!-- " in content and "Territory: src/example/" in content
                    command = "compile"
                return [[cur_stage, command, tid]] if parsed["stage_action"] == "ready" or not placeholder else []

            def _post_check(parsed: dict[str, Any], _before_head: str, _output_head: str) -> list[str]:
                errors = []
                if parsed.get("artifact"):
                    resolved = self._resolve_optional_artifact(task_ref, tree, parsed["artifact"])
                    if resolved is None:
                        errors.append(f"artifact file `{parsed['artifact']}` does not exist on disk; create it or fix the path")
                    else:
                        parsed["artifact"] = resolved

                if cur_stage == "spec" and parsed.get("no_spec_changes"):
                    spec_path = tdir / "spec.md"
                    spec_text = spec_path.read_text(encoding="utf-8", errors="replace") if spec_path.is_file() else ""
                    if not spec_text or "<!-- Write `none` if no product rules change" in spec_text:
                        reason = (parsed.get("settled") or "No lasting product rules change.").strip()
                        atomic_write_text(spec_path, f"# {st['goal']}\n\n## Why\n{reason}\n\n## Spec\nnone\n")

                commands = draft_commands(parsed)
                if parsed["stage_action"] == "ready" and not commands:
                    errors.append(f"stage_action is 'ready' but `{tdir / f'{cur_stage}.md'}` does not exist")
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
                        errors.append(f"runweld {cur_stage} {commands[0][1]} failed: {exc.message}")

                if cur_stage == "plan" and parsed["stage_action"] == "ready" and not (tdir / "summary.md").is_file():
                    errors.append(f"stage_action is 'ready' but `{tdir / 'summary.md'}` does not exist — write <=350 words to `{tdir / 'summary.md'}`")
                return errors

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

            def record_no_spec_reason() -> None:
                if cur_stage == "spec" and parsed.get("no_spec_changes") and parsed.get("settled"):
                    with mutate_state(task_ref) as mst:
                        mst["spec"]["none_reason"] = parsed["settled"]

            apply_result(task_ref, attempt, draft_commands(parsed), mutate=record_no_spec_reason)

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
