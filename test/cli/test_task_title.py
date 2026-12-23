"""Tests for short task title model, CLI editing, Clarify/Plan refinement, and planner_turn validation."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest

from cli_helpers import make_repo, run_cli as _run_cli
from runweld.core.schema import (
    MAX_TASK_TITLE_CHARS,
    derive_task_title,
    effective_task_title,
    initial_task_state,
    validate_task_title,
)
from runweld.core.structured import (
    StructuredValidationError,
    format_output_schema,
    format_repair_prompt,
    validate_planner_turn,
)
from runweld.engine.results import assignment_scope, planner_artifacts
from runweld.engine.stages.drafting import DraftingStageMixin
from runweld.errors import RunweldError
from runweld.prompts import render_prompt
from runweld.state import db
from runweld.state.schema import (
    MAX_TASK_TITLE_CHARS as STATE_MAX_TASK_TITLE_CHARS,
    derive_task_title as state_derive_task_title,
    effective_task_title as state_effective_task_title,
    validate_task_title as state_validate_task_title,
)
from runweld.state.store import load_state, mutate_state, resolve_task_ref


def run_cli(args: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
    proc = _run_cli(args, cwd=cwd, env=env)
    return proc.returncode, proc.stdout, proc.stderr


class TestTaskTitleModel(unittest.TestCase):
    def test_planning_early_progress_title_helpers_and_reexports(self) -> None:
        self.assertEqual(MAX_TASK_TITLE_CHARS, 100)
        self.assertEqual(STATE_MAX_TASK_TITLE_CHARS, MAX_TASK_TITLE_CHARS)
        self.assertIs(state_validate_task_title, validate_task_title)
        self.assertIs(state_derive_task_title, derive_task_title)
        self.assertIs(state_effective_task_title, effective_task_title)

        # Valid single-line title up to 100 chars
        exact_100 = "A" * 100
        self.assertEqual(validate_task_title(f"  {exact_100}  "), exact_100)

        # Reject empty, multiline, null-byte, or >100 chars (never silently truncate)
        for bad in ("", "   ", "Line 1\nLine 2", "Line 1\rLine 2", "Bad\0title", "X" * 101):
            with self.assertRaises(RunweldError):
                validate_task_title(bad)

        # Deterministic derivation from first line / sentence of multiline goal
        multiline_goal = (
            "Short mobile inbox titles for scannable cards.\n\n"
            "Second paragraph with extensive implementation details that should not appear in the title."
        )
        derived = derive_task_title(multiline_goal)
        self.assertEqual(derived, "Short mobile inbox titles for scannable cards.")
        self.assertLessEqual(len(derived), MAX_TASK_TITLE_CHARS)
        self.assertNotIn("\n", derived)

        # Long single-paragraph goal derives from first sentence when it fits
        long_sentence_goal = (
            "Refactor inbox session payloads for mobile readability. "
            + "Additional background context explaining why long descriptions clutter mobile cards. " * 3
        )
        derived_sentence = derive_task_title(long_sentence_goal)
        self.assertEqual(derived_sentence, "Refactor inbox session payloads for mobile readability.")
        self.assertLessEqual(len(derived_sentence), MAX_TASK_TITLE_CHARS)

        # Very long single sentence without early break is deterministically bounded <= 100 chars
        very_long = "Implement " + " ".join(f"segment{i}" for i in range(40))
        derived_bounded = derive_task_title(very_long)
        self.assertLessEqual(len(derived_bounded), MAX_TASK_TITLE_CHARS)
        self.assertNotIn("\n", derived_bounded)
        self.assertTrue(derived_bounded.startswith("Implement "))

        # initial_task_state stores title while keeping full goal intact
        st_explicit = initial_task_state(
            task_id="t1",
            folder="2026-12-23-t1",
            goal=multiline_goal,
            title="Custom short title",
            bug=False,
            branch="runweld/t1",
            base="0" * 40,
            worktree="/tmp/wt",
            run_config={},
        )
        self.assertEqual(st_explicit["title"], "Custom short title")
        self.assertEqual(st_explicit["goal"], multiline_goal)
        self.assertEqual(effective_task_title(st_explicit), "Custom short title")

        st_derived = initial_task_state(
            task_id="t2",
            folder="2026-12-23-t2",
            goal=multiline_goal,
            bug=False,
            branch="runweld/t2",
            base="0" * 40,
            worktree="/tmp/wt",
            run_config={},
        )
        self.assertEqual(st_derived["title"], "Short mobile inbox titles for scannable cards.")
        self.assertEqual(st_derived["goal"], multiline_goal)

        # Legacy task state without `title` falls back cleanly via effective_task_title
        legacy = {"id": "legacy-task", "goal": multiline_goal}
        self.assertEqual(effective_task_title(legacy), "Short mobile inbox titles for scannable cards.")


class TestTaskTitleCLI(unittest.TestCase):
    def test_planning_early_progress_cli_start_edit_list_status_next(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            repo = make_repo(tmp_path)
            env = {**os.environ, "RUNWELD_STATE_DIR": str(state_dir), "RUNWELD_DISABLE_INBOX_WAKE": "1"}

            rc, out, err = run_cli(["factory", "init", "personal"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(
                ["project", "onboard", "--factory", "personal", "--finish-how", "ff-only", "--finish-target", "main"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)

            # 1. Start task with explicit --title
            full_goal_1 = "Full detailed goal for explicit title task.\nWith multiple lines of requirements."
            rc, out, err = run_cli(
                ["task", "start", "explicit-t", "--goal", full_goal_1, "--title", "Explicit mobile title", "--json"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            started_1 = json.loads(out)
            self.assertEqual(started_1["title"], "Explicit mobile title")

            # 2. Start task omitting --title with long multiline goal
            full_goal_2 = (
                "First line becomes the derived title for mobile cards.\n\n"
                "Second paragraph describes extra constraints and edge cases in detail."
            )
            rc, out, err = run_cli(
                ["task", "start", "derived-t", "--goal", full_goal_2, "--json"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            started_2 = json.loads(out)
            self.assertEqual(started_2["title"], "First line becomes the derived title for mobile cards.")

            # 3. Reject >100-char title and multiline title on task start without creating task
            rc, out, err = run_cli(
                ["task", "start", "bad-long", "--goal", "Some goal", "--title", "T" * 101, "--json"],
                cwd=repo,
                env=env,
            )
            self.assertNotEqual(rc, 0)
            rc, out, err = run_cli(
                ["task", "start", "bad-multi", "--goal", "Some goal", "--title", "Line 1\nLine 2", "--json"],
                cwd=repo,
                env=env,
            )
            self.assertNotEqual(rc, 0)

            # 4. Expose title in task list, task status, and next while keeping full goal intact
            rc, out, err = run_cli(["task", "list", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            listed = {row["id"]: row for row in json.loads(out)}
            self.assertNotIn("bad-long", listed)
            self.assertNotIn("bad-multi", listed)
            self.assertEqual(listed["explicit-t"]["title"], "Explicit mobile title")
            self.assertEqual(listed["explicit-t"]["goal"], full_goal_1)
            self.assertEqual(listed["derived-t"]["title"], "First line becomes the derived title for mobile cards.")
            self.assertEqual(listed["derived-t"]["goal"], full_goal_2)

            rc, out, err = run_cli(["task", "status", "explicit-t", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            status_1 = json.loads(out)
            self.assertEqual(status_1["title"], "Explicit mobile title")
            self.assertEqual(status_1["goal"], full_goal_1)

            rc, out, err = run_cli(["next", "explicit-t", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            next_1 = json.loads(out)
            self.assertEqual(next_1["title"], "Explicit mobile title")
            self.assertEqual(next_1["goal"], full_goal_1)

            rc, out, err = run_cli(["next", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            proj_next = json.loads(out)
            next_by_id = {row["id"]: row for row in proj_next["tasks"]}
            self.assertEqual(next_by_id["explicit-t"]["title"], "Explicit mobile title")

            # 5. Refine title via clarify save --title without altering goal
            rc, _, err = run_cli(["clarify", "start", "explicit-t"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            rc, _, err = run_cli(
                ["clarify", "save", "explicit-t", "--result", "Clarified scope", "--title", "Refined during clarify"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(["task", "status", "explicit-t", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            st_after_clarify = json.loads(out)
            self.assertEqual(st_after_clarify["title"], "Refined during clarify")
            self.assertEqual(st_after_clarify["goal"], full_goal_1)

            # Reject overlong title on clarify save
            rc, _, _ = run_cli(
                ["clarify", "save", "explicit-t", "--title", "Z" * 101],
                cwd=repo,
                env=env,
            )
            self.assertNotEqual(rc, 0)

            # 6. Refine title via prototype save --title
            rc, _, err = run_cli(
                ["clarify", "done", "explicit-t", "--result", "Settled", "--by", "Oleg", "--words", "approved"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            rc, _, err = run_cli(["prototype", "start", "explicit-t"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            rc, _, err = run_cli(
                ["prototype", "save", "explicit-t", "--result", "Variant A", "--title", "Refined during prototype"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(["task", "status", "explicit-t", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["title"], "Refined during prototype")

            # 7. Refine title via `runweld task title` during plan stage
            rc, _, err = run_cli(
                ["prototype", "skip", "explicit-t", "--by", "Oleg", "--words", "skip proto"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(
                ["task", "title", "explicit-t", "--title", "Refined during plan", "--json"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            title_res = json.loads(out)
            self.assertEqual(title_res["title"], "Refined during plan")
            self.assertEqual(title_res["goal"], full_goal_1)

            # 8. `task title` rejects stages after plan (e.g. build)
            old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
            try:
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                tref = resolve_task_ref(factory_name="personal", project_slug="project", task_id="explicit-t")
                with mutate_state(tref) as st:
                    st["stage"] = "build"
            finally:
                if old_state_dir is None:
                    os.environ.pop("RUNWELD_STATE_DIR", None)
                else:
                    os.environ["RUNWELD_STATE_DIR"] = old_state_dir

            rc, _, _ = run_cli(
                ["task", "title", "explicit-t", "--title", "Late title edit", "--json"],
                cwd=repo,
                env=env,
            )
            self.assertNotEqual(rc, 0)

            # 9. Bug task: clarify bug save --title
            rc, _, err = run_cli(
                ["task", "start", "bug-t", "--bug", "--goal", "Fix crash on empty title\nDetails here"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            rc, _, err = run_cli(["clarify", "bug", "start", "bug-t"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            rc, _, err = run_cli(
                ["clarify", "bug", "save", "bug-t", "--result", "Reproduced", "--title", "Fix empty title crash"],
                cwd=repo,
                env=env,
            )
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(["task", "status", "bug-t", "--json"], cwd=repo, env=env)
            self.assertEqual(rc, 0, err)
            bug_st = json.loads(out)
            self.assertEqual(bug_st["title"], "Fix empty title crash")
            self.assertEqual(bug_st["goal"], "Fix crash on empty title\nDetails here")


class TestPlannerTurnTitle(unittest.TestCase):
    def test_planning_early_progress_planner_turn_validation_and_prompt(self) -> None:
        # Schema and prompt declare title limit upfront
        schema_md = format_output_schema("planner_turn", stage="clarify", is_bug=False)
        self.assertIn('"title"', schema_md)
        self.assertIn("100", schema_md)

        rendered = render_prompt(
            "planner",
            task_id="demo",
            project="personal/app",
            title="Short title",
            goal="Full goal text",
            stage="clarify",
            output_instructions=schema_md,
        )
        self.assertIn("Short title", rendered)
        self.assertIn("100", rendered)

        # Valid optional title passes
        parsed = validate_planner_turn(
            {"reply": "Refined scope.", "action": "ask_human", "questions": ["Proceed?"], "title": "Crisp refined title"},
            stage="clarify",
        )
        self.assertEqual(parsed["title"], "Crisp refined title")

        # Omitted or null title is allowed
        parsed_none = validate_planner_turn(
            {"reply": "Proceeding.", "action": "ask_human", "questions": ["Proceed?"]},
            stage="clarify",
        )
        self.assertIsNone(parsed_none["title"])

        # Overlong title is rejected (never truncated) and surfaced in repair prompt
        with self.assertRaises(StructuredValidationError) as ctx_long:
            validate_planner_turn(
                {"reply": "Hi", "action": "ask_human", "questions": ["Q?"], "title": "W" * 101},
                stage="clarify",
            )
        self.assertTrue(any("100" in e for e in ctx_long.exception.errors), ctx_long.exception.errors)
        repair = format_repair_prompt("planner_turn", ctx_long.exception.errors)
        self.assertIn("100", repair)

        # Multiline title is rejected
        with self.assertRaises(StructuredValidationError) as ctx_multi:
            validate_planner_turn(
                {"reply": "Hi", "action": "ask_human", "questions": ["Q?"], "title": "First\nSecond"},
                stage="plan",
            )
        self.assertTrue(any("single-line" in e.lower() or "newline" in e.lower() for e in ctx_multi.exception.errors))

    def test_planning_early_progress_drafting_applies_planner_title(self) -> None:
        class _FakeResult:
            ok = True
            stopped = False
            error = ""

        class _FakeDrafting(DraftingStageMixin):
            def __init__(self, parsed_turn: dict) -> None:
                self._parsed_turn = parsed_turn
                self.captured_prompt = ""

            def _emit(self, _event: str, _payload: dict) -> None:
                return

            async def _run_structured_attempt(self, task_ref, st, **kwargs):
                self.captured_prompt = kwargs["prompt"]
                assignment = {
                    "version": 11,
                    "schema": kwargs["schema_kind"],
                    "subkey": kwargs["subkey"],
                    "scope": assignment_scope(task_ref, st, kwargs["schema_kind"], kwargs["subkey"]),
                    "before_head": st["base"],
                    "artifacts": planner_artifacts(task_ref, kwargs["stage"]),
                }
                att = db.insert_attempt(
                    task_ref.pk,
                    stage=kwargs["stage"],
                    subkey=kwargs["subkey"],
                    role="planner",
                    provider="codex",
                    model="gpt-5",
                    effort="high",
                    status="running",
                    assignment=assignment,
                )
                db.finish_attempt(
                    att["id"],
                    status="done",
                    result_json=self._parsed_turn,
                    result_head=st["base"],
                )
                att = next(a for a in db.list_attempts(task_ref.pk) if a["id"] == att["id"])
                return att, _FakeResult(), dict(self._parsed_turn)

        old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
        old_disable_wake = os.environ.get("RUNWELD_DISABLE_INBOX_WAKE")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                repo = make_repo(tmp_path)
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                env = dict(os.environ)

                rc, _, err = run_cli(["factory", "init", "personal"], cwd=repo, env=env)
                self.assertEqual(rc, 0, err)
                rc, _, err = run_cli(["project", "onboard", "--factory", "personal"], cwd=repo, env=env)
                self.assertEqual(rc, 0, err)
                orig_goal = "Original long goal\nWith second line preserved."
                rc, _, err = run_cli(["task", "start", "planner-t", "--goal", orig_goal], cwd=repo, env=env)
                self.assertEqual(rc, 0, err)

                tref = resolve_task_ref(factory_name="personal", project_slug="project", task_id="planner-t")
                fake = _FakeDrafting(
                    {
                        "reply": "Let's confirm the title.",
                        "action": "ask_human",
                        "stage_action": "continue",
                        "questions": ["Ready?"],
                        "question_items": [{"question": "Ready?", "context": None, "options": []}],
                        "scouts": [],
                        "prototyper": None,
                        "settled": "Initial scope",
                        "artifact": None,
                        "repro_command": None,
                        "no_spec_changes": False,
                        "title": "Planner-refined short title",
                    }
                )
                res = asyncio.run(fake._drive_prep_step(tref, prep=True))
                self.assertTrue(res["ok"], res)
                self.assertIn("Original long goal", fake.captured_prompt)
                st_after = load_state(tref)
                self.assertEqual(st_after["title"], "Planner-refined short title")
                self.assertEqual(st_after["goal"], orig_goal)
        finally:
            if old_state_dir is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_state_dir
            if old_disable_wake is None:
                os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
            else:
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = old_disable_wake


if __name__ == "__main__":
    unittest.main()
