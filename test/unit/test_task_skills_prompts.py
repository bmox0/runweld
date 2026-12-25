"""Behavioral unit tests for task skills prompt rendering, workflow briefs, and `next` routing."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from runweld.core.io import sha256_text
from runweld.core.models import TaskRef
from runweld.core.schema import initial_task_state
from runweld.engine.next_router import build_next_payload
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.verify import head_sha
from runweld.prompts import render_prompt
from runweld.state import db
from runweld.state.store import mutate_state, write_task_run_toml
from runweld.workflow.build import build_phase_brief, render_round_brief
from runweld.workflow.judge import judge_brief
from runweld.workflow.review import (
    render_fix_brief,
    review_brief,
    review_fix_brief,
    review_verify_brief,
    review_verify_result,
)
from runweld.workflow.spec_plan import compute_live_plan_revision


def _init_git_repo(repo_dir: Path, branch: str = "main") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Runweld Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    if branch != "main":
        subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    return head_sha(repo_dir)


def _write_project_skill(worktree: Path, name: str, description: str) -> Path:
    skill_path = worktree / ".agents" / "skills" / name / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\nFollow these project rules.\n",
        encoding="utf-8",
    )
    return skill_path


def _base_run_cfg(*, skills: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "tiers": {
            "primary": {"provider": "claude", "model": "claude-opus"},
            "secondary": {"provider": "codex", "model": "gpt-5"},
        },
        "executors": {},
        "checks": {
            "phase": ["pytest"],
            "full": ["test -f README.md"],
            "required": ["test -f README.md"],
            "phases": {"1": ["test -f README.md"]},
        },
        "runtime": {"e2e": "test -f README.md"},
        "requirements": {},
        "skills": list(skills or []),
        "finish": {"how": "ff-only", "target": "main"},
    }


class TestPromptTemplatesSkillsBlock(unittest.TestCase):
    """Verify every skill-aware prompt template renders populated skills_block and omits empty cleanly."""

    SAMPLE_SKILLS_BLOCK = (
        "## Task Skills\n\n"
        "- `vue-development` (project): `/repo/.agents/skills/vue-development/SKILL.md` — "
        "Vue 3 Composition API conventions"
    )

    def _template_cases(self) -> list[tuple[str, dict[str, Any], str | None]]:
        return [
            (
                "prototyper",
                {
                    "task_id": "t-1",
                    "kind": "ui",
                    "executor": "codex / gpt-5",
                    "goal": "Build settings drawer",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "artifacts_dir": "/task/artifacts",
                    "artifact_name": "preview.html",
                    "prototype_brief": "Show two drawer layouts.",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                None,
            ),
            (
                "implementer-phase",
                {
                    "task_id": "t-1",
                    "phase_n": 1,
                    "phase_title": "Core API",
                    "executor": "codex / gpt-5",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "territory": "src/api/",
                    "grants": "none",
                    "spec_file": "/task/spec.md",
                    "plan_file": "/task/plan.md",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "phase_checks": "pytest",
                    "note_block": "",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                None,
            ),
            (
                "implementer-fix",
                {
                    "task_id": "t-1",
                    "cycle_id": 1,
                    "fix_n": 1,
                    "executor": "codex / gpt-5",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "items_block": "- `D1` (defect, major): fix edge case",
                    "history_block": "",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                None,
            ),
            (
                "implementer-round",
                {
                    "task_id": "t-1",
                    "round_n": 1,
                    "round_kind": "human",
                    "executor": "codex / gpt-5",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "conflict_block": "",
                    "items_block": "- Note #1 [missed]: adjust spacing",
                    "history_block": "",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                None,
            ),
            (
                "implementer-round",
                {
                    "task_id": "t-1",
                    "round_n": 2,
                    "round_kind": "judge",
                    "executor": "codex / gpt-5",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "conflict_block": "",
                    "items_block": "- Note #2 [defect]: tighten error path",
                    "history_block": "",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                "## Owner comment\n\nKeep the public API intact.",
            ),
            (
                "reviewer",
                {
                    "task_id": "t-1",
                    "assignment": "cycle-1-initial",
                    "executor": "claude / claude-opus",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "commit_range": "abc..def",
                    "range_scope": " (Full)",
                    "spec_file": "/task/spec.md",
                    "plan_file": "/task/plan.md",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "scope_block": "## Full Review Scope\n\nInspect diff.",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                None,
            ),
            (
                "verifier",
                {
                    "task_id": "t-1",
                    "cycle_id": 1,
                    "executor": "codex / gpt-5",
                    "worktree": "/repo",
                    "head": "deadbeef1234",
                    "artifacts_dir": "/task/artifacts",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "output_instructions": "Return JSON.",
                    "cases_block": "### Case 1: CLI succeeds",
                },
                None,
            ),
            (
                "judge",
                {
                    "task_id": "t-1",
                    "cycle_id": 1,
                    "executor": "claude / claude-opus",
                    "worktree": "/repo",
                    "branch": "task/t-1",
                    "head": "deadbeef1234",
                    "spec_file": "/task/spec.md",
                    "plan_file": "/task/plan.md",
                    "knowledge_block": "- **Project AGENTS.md:** `/repo/AGENTS.md`",
                    "question_answer_block": "",
                    "note_block": "",
                    "items_block": "- None",
                    "output_instructions": "Return JSON.",
                    "role_guide": "Role guide text.",
                },
                None,
            ),
        ]

    def test_every_template_renders_populated_skills_block_and_omits_empty_cleanly(self) -> None:
        for template_name, values, verbatim in self._template_cases():
            with self.subTest(template=template_name, has_verbatim=verbatim is not None):
                rendered_with = render_prompt(
                    template_name,
                    values,
                    verbatim_block=verbatim,
                    skills_block=self.SAMPLE_SKILLS_BLOCK,
                )
                self.assertIn(self.SAMPLE_SKILLS_BLOCK, rendered_with)
                self.assertNotIn("{{skills_block}}", rendered_with)
                self.assertNotIn("\n\n\n", rendered_with)

                rendered_empty = render_prompt(
                    template_name,
                    values,
                    verbatim_block=verbatim,
                    skills_block="",
                )
                self.assertNotIn("vue-development", rendered_empty)
                self.assertNotIn("{{skills_block}}", rendered_empty)
                self.assertNotIn("\n\n\n", rendered_empty)

                rendered_omitted = render_prompt(
                    template_name,
                    values,
                    verbatim_block=verbatim,
                )
                self.assertEqual(rendered_empty, rendered_omitted)

    def test_planner_prompt_documents_stage_skills_guidance(self) -> None:
        rendered = render_prompt(
            "planner",
            task_id="t-1",
            project="f1/demo",
            title="Add skills",
            goal="Wire skills",
            stage="plan",
            worktree="/repo",
            branch="task/t-1",
            task_dir="/task",
            artifacts_dir="/task/artifacts",
            spec_file="/task/spec.md",
            plan_file="/task/plan.md",
            summary_file="/task/summary.md",
            run_file="/task/run.toml",
            knowledge_block="",
            handoff_block="",
            stage_guide="",
            conversation_history="",
            user_message="Draft plan",
            output_instructions="Return JSON.",
        )
        self.assertIn("prototyper.skills", rendered)
        self.assertIn("[[skills]]", rendered)


class TestTaskSkillsWorkflowBriefsAndNextRouter(unittest.TestCase):
    """Verify workflow brief renderers and `build_next_payload` expose task & available skills."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-task-skills-test-")
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.state_dir),
                "HOME": str(self.fake_home),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        self.factory_root = self.root / "factory"
        self.factory_root.mkdir(parents=True, exist_ok=True)
        self.factory = db.register_factory("f1", self.factory_root)
        write_factory_config(self.factory, {"name": "f1", "profiles": {}, "pipeline": {"max_auto_rounds": 1}})
        self.checkout = self.root / "repo"
        self.base_sha = _init_git_repo(self.checkout, branch="main")
        self.project = db.register_project("f1", "demo", self.checkout)
        write_project_file(
            self.project,
            {"slug": "demo", "checks": {"phase": ["pytest"], "full": ["test -f README.md"], "required": ["test -f README.md"]}},
        )

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _create_task(
        self,
        task_id: str,
        *,
        stage: str,
        skills: list[dict[str, str]] | None = None,
        approved: bool = False,
        write_run_toml: bool = False,
    ) -> tuple[TaskRef, Path, dict[str, Any]]:
        tree = self.root / "worktrees" / task_id
        tree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "worktree", "add", "-b", f"task/{task_id}", str(tree), "main"],
            cwd=self.checkout,
            check=True,
            capture_output=True,
        )
        task_dir = self.factory_root / "projects" / "demo" / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "artifacts").mkdir(parents=True, exist_ok=True)

        plan_md = (
            "# Feature plan\n\n"
            "## Phases\n\n"
            "### Phase 1: Implement\n"
            "Territory: README.md\n"
            "Waits: none\n\n"
            "Update feature.\n\n"
            "## Done\n\n"
            "1. README exists.\n"
        )
        (task_dir / "plan.md").write_text(plan_md, encoding="utf-8")
        (task_dir / "spec.md").write_text("# Spec\n\n## Why\nNone.\n\n## Spec\nnone\n", encoding="utf-8")
        (task_dir / "summary.md").write_text("Summary.\n", encoding="utf-8")

        run_cfg = _base_run_cfg(skills=skills)
        if write_run_toml:
            write_task_run_toml(task_dir, run_cfg)

        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Verify task skills propagation",
            bug=False,
            branch=f"task/{task_id}",
            base=self.base_sha,
            worktree=str(tree),
            run_config=run_cfg,
        )
        state["stage"] = stage
        state["alloc"]["setup_done"] = True
        state["plan"]["phases"] = [
            {
                "n": 1,
                "title": "Implement",
                "territory": ["README.md"],
                "waits": [],
                "grants": [],
                "status": "in progress",
                "before_head": self.base_sha,
                "report": None,
            }
        ]
        state["plan"]["done_cases"] = [{"n": 1, "text": "README exists.", "manual": False}]

        if approved:
            plan_digest = sha256_text(plan_md)
            state["spec"]["status"] = "approved"
            state["spec"]["none"] = True
            state["spec"]["approved"] = {"by": "human", "at": db.utc_now(), "digest": "none"}
            state["plan"]["status"] = "approved"
            state["plan"]["compiled_digest"] = plan_digest
            revision = compute_live_plan_revision(task_dir, state, require_ready=False)
            assert revision is not None
            state["plan"]["approved"] = {
                "by": "human",
                "at": db.utc_now(),
                "revision": revision,
                "digest": plan_digest,
            }

        ref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=state,
        )
        return ref, tree, state

    def test_build_phase_and_round_briefs_include_task_skills(self) -> None:
        ref, tree, st = self._create_task("t-build", stage="build", approved=True)
        skill_path = _write_project_skill(tree, "api-conventions", "Strict REST naming and error envelopes")
        selected = [
            {
                "name": "api-conventions",
                "scope": "project",
                "path": str(skill_path),
                "description": "Strict REST naming and error envelopes",
            }
        ]
        with mutate_state(ref) as mst:
            mst["run"]["skills"] = selected
            st = dict(mst)

        args = SimpleNamespace(factory="f1", project="demo", id="t-build", n=1, note=None)
        res = build_phase_brief(args)
        phase_brief = Path(res.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("api-conventions", phase_brief)
        self.assertIn(str(skill_path), phase_brief)
        self.assertIn("Strict REST naming and error envelopes", phase_brief)
        self.assertNotIn("{{skills_block}}", phase_brief)

        rnd = {"n": 1, "kind": "human", "notes": [1], "conflict": None}
        st["notes"] = [{"n": 1, "cause": "missed", "text": "Handle empty query", "author": "human", "status": "in-round"}]
        round_brief = render_round_brief(
            ref,
            st,
            rnd,
            executor="codex / gpt-5",
            knowledge_block="",
            output_instructions="Report command.",
        )
        self.assertIn("api-conventions", round_brief)
        self.assertIn(str(skill_path), round_brief)
        self.assertIn("Strict REST naming and error envelopes", round_brief)
        self.assertNotIn("{{skills_block}}", round_brief)

        # Empty skills list renders cleanly without skill content or placeholder.
        with mutate_state(ref) as mst:
            mst["run"]["skills"] = []
        res_empty = build_phase_brief(args)
        phase_brief_empty = Path(res_empty.data["brief"]).read_text(encoding="utf-8")
        self.assertNotIn("api-conventions", phase_brief_empty)
        self.assertNotIn("{{skills_block}}", phase_brief_empty)

    def test_review_fix_verify_and_judge_briefs_include_task_skills(self) -> None:
        ref, tree, st = self._create_task("t-review", stage="review", approved=True)
        skill_path = _write_project_skill(tree, "security-review", "Verify auth checks and input sanitization")
        selected = [
            {
                "name": "security-review",
                "scope": "project",
                "path": str(skill_path),
                "description": "Verify auth checks and input sanitization",
            }
        ]
        st["run"]["skills"] = selected
        cur_head = head_sha(tree)
        exp_range = f"{self.base_sha}..{cur_head}"
        capture_file = ref.task_dir / "artifacts" / "case1-step1.log"
        capture_file.write_text("ok\n", encoding="utf-8")

        cycle: dict[str, Any] = {
            "id": 1,
            "round": None,
            "head": cur_head,
            "checks": [
                {
                    "cmd": "test -f README.md",
                    "exit_code": 0,
                    "head": cur_head,
                    "log": None,
                    "at": db.utc_now(),
                    "clean": True,
                }
            ],
            "reviews": [
                {
                    "assignment": "cycle-1-initial",
                    "range": exp_range,
                    "head": cur_head,
                    "at": db.utc_now(),
                    "scope": "full",
                    "coverage": [{"req": "done:1", "status": "deferred_to_verifier", "evidence": "Verify CLI"}],
                }
            ],
            "findings": [],
            "results": [],
            "fixes": [],
            "at": db.utc_now(),
        }
        with mutate_state(ref) as mst:
            mst["run"]["skills"] = selected
            mst["review"]["cycles"] = [cycle]
            st = dict(mst)

        # Record real verify evidence via public entry point so judge_brief sees valid step receipts
        review_verify_result(
            SimpleNamespace(
                factory="f1",
                project="demo",
                id="t-review",
                cycle=1,
                head=cur_head,
                case=1,
                steps_json='[{"step": "verify", "outcome": "passed", "capture": "case1-step1.log"}]',
                outcome=None,
                width=None,
            )
        )

        # Reviewer brief
        rev_res = review_brief(SimpleNamespace(factory="f1", project="demo", id="t-review"))
        rev_text = Path(rev_res.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("security-review", rev_text)
        self.assertIn(str(skill_path), rev_text)
        self.assertNotIn("{{skills_block}}", rev_text)

        # Verifier brief
        ver_res = review_verify_brief(SimpleNamespace(factory="f1", project="demo", id="t-review", cases="1", note=None))
        ver_text = Path(ver_res.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("security-review", ver_text)
        self.assertIn(str(skill_path), ver_text)
        self.assertNotIn("{{skills_block}}", ver_text)

        # Judge brief
        jdg_res = judge_brief(SimpleNamespace(factory="f1", project="demo", id="t-review", note=None))
        jdg_text = Path(jdg_res.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("security-review", jdg_text)
        self.assertIn(str(skill_path), jdg_text)
        self.assertNotIn("{{skills_block}}", jdg_text)

        # Fix brief (both render_fix_brief and review_fix_brief)
        fix_obj = {
            "n": 1,
            "items": [{"id": "D1", "kind": "defect", "severity": "major", "summary": "Fix auth guard"}],
            "status": "open",
            "before_head": cur_head,
            "report": None,
            "at": db.utc_now(),
        }
        with mutate_state(ref) as mst:
            mst["review"]["cycles"][-1]["fixes"] = [fix_obj]
            st = dict(mst)
            cycle = st["review"]["cycles"][-1]

        fix_direct = render_fix_brief(
            ref,
            st,
            cycle,
            fix_obj,
            executor="codex / gpt-5",
            knowledge_block="",
            output_instructions="Report fix.",
        )
        self.assertIn("security-review", fix_direct)
        self.assertIn(str(skill_path), fix_direct)
        self.assertNotIn("{{skills_block}}", fix_direct)

        fix_res = review_fix_brief(SimpleNamespace(factory="f1", project="demo", id="t-review"))
        fix_text = Path(fix_res.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("security-review", fix_text)
        self.assertIn(str(skill_path), fix_text)

    def test_build_next_payload_exposes_available_skills_on_clarify_and_plan_and_selected_skills(self) -> None:
        # 1. Clarify stage: freshly discovers skills from worktree
        _ref_c, tree_c, _st_c = self._create_task("t-clarify", stage="clarify", write_run_toml=True)
        clarify_skill = _write_project_skill(tree_c, "domain-glossary", "Project domain terminology")

        payload_c = build_next_payload(factory_name="f1", project_slug="demo", task_id="t-clarify")
        ctx_c = payload_c["context"]
        self.assertEqual(ctx_c["skills"], [])
        self.assertIn("available_skills", ctx_c)
        avail_names_c = {s["name"]: s for s in ctx_c["available_skills"]}
        self.assertIn("domain-glossary", avail_names_c)
        self.assertEqual(avail_names_c["domain-glossary"]["scope"], "project")
        self.assertEqual(avail_names_c["domain-glossary"]["path"], str(clarify_skill))

        # 2. Plan stage: exposes both freshly discovered available_skills and run.toml [[skills]]
        selected_for_plan = [
            {
                "name": "testing-rules",
                "scope": "project",
                "path": str((self.root / "worktrees" / "t-plan" / ".agents" / "skills" / "testing-rules" / "SKILL.md")),
                "description": "Behavioral testing rules",
            }
        ]
        _ref_p, tree_p, _st_p = self._create_task(
            "t-plan",
            stage="plan",
            skills=selected_for_plan,
            write_run_toml=True,
        )
        plan_skill = _write_project_skill(tree_p, "testing-rules", "Behavioral testing rules")

        payload_p = build_next_payload(factory_name="f1", project_slug="demo", task_id="t-plan")
        ctx_p = payload_p["context"]
        self.assertEqual(len(ctx_p["skills"]), 1)
        self.assertEqual(ctx_p["skills"][0]["name"], "testing-rules")
        self.assertIn("available_skills", ctx_p)
        avail_names_p = {s["name"]: s for s in ctx_p["available_skills"]}
        self.assertIn("testing-rules", avail_names_p)
        self.assertEqual(avail_names_p["testing-rules"]["path"], str(plan_skill))

        # 3. Build stage: exposes selected skills, omits discovery-stage available_skills
        _ref_b, _tree_b, _st_b = self._create_task(
            "t-build-next",
            stage="build",
            skills=selected_for_plan,
            approved=True,
        )
        payload_b = build_next_payload(factory_name="f1", project_slug="demo", task_id="t-build-next")
        ctx_b = payload_b["context"]
        self.assertEqual(len(ctx_b["skills"]), 1)
        self.assertEqual(ctx_b["skills"][0]["name"], "testing-rules")
        self.assertNotIn("available_skills", ctx_b)


if __name__ == "__main__":
    unittest.main()
