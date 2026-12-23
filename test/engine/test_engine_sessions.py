"""CLI tests for Runweld engine session scoping and hot Planner session reuse."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from cli_helpers import (
    complete_clarify,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)

from runweld.engine.sessions import prior_session, save_session_record, session_record
from runweld.runners import RunRequest
from runweld.state import db


class EngineSessionsTests(unittest.TestCase):
    def test_engine_session_scoping(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-sessions-test-") as tmp_str:
            tmp = Path(tmp_str).resolve()
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            project = db.get_project_by_key("work", "project")
            assert project is not None

            def task(task_id: str):
                run_cli(["task", "start", task_id, "--goal", "Fixture"], cwd=repo, state_dir=state_dir, check=True)
                ref, state = db.get_task(project.id, task_id)
                state["plan"]["phases"] = [
                    {"n": 1, "territory": ["src/a.py"], "grants": []},
                    {"n": 2, "territory": ["src/b.py"], "grants": []},
                ]
                return ref, state

            ref, state = task("session-test")
            other_ref, other_state = task("other-task")

            def attempt(
                subkey,
                expected,
                *,
                output,
                stage="build",
                role="implementer",
                task_ref=ref,
                st=state,
                provider="codex",
                model="model-a",
                effort="high",
                explicit=None,
                status="done",
                rejected=None,
                legacy=False,
                prompt="Current brief",
                cycle_id=1,
                **options,
            ):
                options.setdefault("full_access", not options.get("read_only"))
                req = RunRequest(prompt=prompt, cwd=task_ref.worktree, model=model, effort=effort, **options)
                record, assignment, repair = session_record(
                    st, req, stage=stage, subkey=subkey, role=role, binary="/usr/bin/true"
                )
                selected = prior_session(
                    task_ref,
                    req,
                    record,
                    provider=provider,
                    stage=stage,
                    role=role,
                    assignment=assignment,
                    repair=repair,
                    repair_session=explicit,
                    cycle_id=cycle_id,
                )
                assert selected == expected, f"build#session-scope: {subkey} selected {selected!r}, expected {expected!r}"
                row = db.insert_attempt(
                    task_ref.pk,
                    stage=stage,
                    subkey=subkey,
                    role=role,
                    provider=provider,
                    model=model,
                    effort=effort,
                    session_id=output,
                )
                if not legacy and prompt.strip():
                    save_session_record(task_ref, row["id"], record)
                db.finish_attempt(row["id"], status=status, result_json=rejected)
                return req

            # build#session-scope — each phase starts fresh and retains only its own context after a grant.
            attempt("phase-1", None, output="first", status="waiting_human")
            attempt("phase-2", None, output="second")
            state["plan"]["phases"][0]["grants"] = ["shared.py"]
            req = attempt("phase-1", "first", output="first", prompt="Current brief: also edit shared.py")
            assert req.prompt == "Current brief: also edit shared.py"
            attempt("phase-2", "second", output="second")

            # build#session-scope — repairs receive the current brief and may reuse rejected output context.
            attempt(
                "phase-2",
                "second",
                output="second",
                status="failed",
                rejected={"repair_errors": ["missing checks"], "text": "{}"},
            )
            brief_dir = ref.task_dir / "briefs"
            brief_dir.mkdir(exist_ok=True)
            (brief_dir / "phase-2.md").write_text("Current phase two brief", encoding="utf-8")
            req = attempt(
                "phase-2-repair-1", "second", output="second", explicit="second", prompt="Include the missing checks"
            )
            assert req.prompt == "Current phase two brief\n\nInclude the missing checks"

            # build#session-scope — fixes and rounds share one separate task-scoped session.
            attempt("fix-c1-1", None, stage="review", output="fixer")
            attempt("round-1", "fixer", output="fixer")
            attempt("phase-1", None, task_ref=other_ref, st=other_state, explicit="first", output="other")

            # build#session-scope — each assessment starts fresh, even if offered a different assessment's ID.
            for stage, role, keys in (
                ("review", "reviewer", ["review-c1", "review-c1-recheck"]),
                ("judge", "judge", ["judge-c1", "judge-c1-v2"]),
            ):
                attempt(keys[0], None, stage=stage, role=role, output="initial", read_only=True)
                attempt(keys[1], None, stage=stage, role=role, output="fresh", explicit="initial", read_only=True)

            (brief_dir / "judge-cycle-1.md").write_text("Current judge brief", encoding="utf-8")
            req = attempt(
                "judge-c1-v2-repair-1",
                None,
                stage="judge",
                role="judge",
                read_only=True,
                output="fresh-repair",
                explicit="fresh",
                prompt="Correct the verdict format",
            )
            assert req.prompt == "Current judge brief\n\nCorrect the verdict format"

            state["plan"]["phases"][0]["grants"] = []
            attempt("phase-1", None, output="narrower", full_access=True)
            attempt("phase-1", None, output="workspace", full_access=False, explicit="narrower")
            attempt("phase-2", None, output="empty-brief", prompt=" ")

            # Provider errors supersede older context and are distinct from repairable validation.
            attempt("phase-1", "workspace", output="workspace", status="failed", full_access=False)
            (brief_dir / "phase-1.md").write_text("Current phase one brief", encoding="utf-8")
            attempt("phase-1-repair-1", None, output="blocked", explicit="workspace", status="failed", full_access=False)
            attempt("phase-1", None, output="fresh")

            # Missing permission evidence and executor changes prevent reuse.
            attempt("phase-2", None, output="legacy", legacy=True)
            attempt("phase-2", None, output="current")
            attempt("phase-2", None, output="different-provider", provider="opencode")
            attempt("phase-2", None, output="different-model", provider="opencode", model="model-b")
            attempt("phase-2", None, output="different-effort", provider="opencode", model="model-b", effort="low")

            # build#session-scope — hot Planner session across clarify -> scout -> prototype -> plan;
            # scouts & prototyper stay strictly cold; handoff & plan approve invalidate Planner session!
            prep_ref, prep_state = task("planner-hot-test")
            attempt(
                "prep-clarify-1",
                None,
                stage="clarify",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-1",
            )
            # Scouts and prototyper are strictly cold even in preparation stages
            attempt(
                "scout-1-auth",
                None,
                stage="clarify",
                role="scout",
                task_ref=prep_ref,
                st=prep_state,
                output="scout-sid-1",
                read_only=True,
            )
            attempt(
                "prototyper-1",
                None,
                stage="prototype",
                role="prototyper",
                task_ref=prep_ref,
                st=prep_state,
                output="proto-sid-1",
            )
            # Planner resumes across clarify -> prototype -> plan (ignoring cold scout/prototyper attempts)
            attempt(
                "prep-clarify-2",
                "plan-sid-1",
                stage="clarify",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-1",
            )
            attempt(
                "prep-prototype-3",
                "plan-sid-1",
                stage="prototype",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-1",
            )
            attempt(
                "prep-plan-4",
                "plan-sid-1",
                stage="plan",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-1",
            )
            # Provider/model/effort changes invalidate hot Planner session
            attempt(
                "prep-plan-5",
                None,
                stage="plan",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-2",
                model="model-b",
            )
            attempt(
                "prep-plan-6",
                "plan-sid-2",
                stage="plan",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-2",
                model="model-b",
            )
            # Explicit handoff resets planner_session (handoff_count increments) -> invalidates hot session
            run_cli(
                ["handoff", "planner-hot-test", "--summary", "Checkpoint"],
                cwd=prep_ref.worktree,
                state_dir=state_dir,
                check=True,
            )
            _, prep_state = db.get_task(project.id, "planner-hot-test")
            attempt(
                "prep-plan-7",
                None,
                stage="plan",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-3",
                model="model-b",
            )
            attempt(
                "prep-plan-8",
                "plan-sid-3",
                stage="plan",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-3",
                model="model-b",
            )
            # plan approve clears planner_session and invalidates hot Planner session
            complete_clarify(
                "planner-hot-test",
                result="Add the proposed source module.",
                cwd=prep_ref.worktree,
                state_dir=state_dir,
            )
            run_cli(
                ["prototype", "skip", "planner-hot-test", "--by", "Tester", "--words", "skip"],
                cwd=prep_ref.worktree,
                state_dir=state_dir,
                check=True,
            )
            run_cli(["plan", "start", "planner-hot-test"], cwd=prep_ref.worktree, state_dir=state_dir, check=True)
            (prep_ref.task_dir / "plan.md").write_text(
                "# Hot Session Plan\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/a.py\nWaits: none\n\n## Done\n\n1. Works — you check\n",
                encoding="utf-8",
            )
            (prep_ref.task_dir / "summary.md").write_text("One phase plan.\n", encoding="utf-8")
            write_run_contract(prep_ref.task_dir, phase_checks={1: ["test -f src/a.py"]})
            run_cli(["plan", "compile", "planner-hot-test"], cwd=prep_ref.worktree, state_dir=state_dir, check=True)
            satisfy_baseline("planner-hot-test", cwd=prep_ref.worktree, state_dir=state_dir)
            rev = json.loads(
                run_cli(
                    ["plan", "review", "planner-hot-test", "--json"],
                    cwd=prep_ref.worktree,
                    state_dir=state_dir,
                    check=True,
                ).stdout
            )["revision"]
            run_cli(
                ["plan", "approve", "planner-hot-test", "--revision", rev, "--by", "Tester", "--words", "go"],
                cwd=prep_ref.worktree,
                state_dir=state_dir,
                check=True,
            )
            _, prep_state = db.get_task(project.id, "planner-hot-test")
            assert prep_state["planner_session"]["session_id"] == "", prep_state["planner_session"]
            attempt(
                "prep-plan-9",
                None,
                stage="plan",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-4",
                model="model-b",
            )
            attempt(
                "prep-build-1",
                None,
                stage="build",
                role="planner",
                task_ref=prep_ref,
                st=prep_state,
                output="plan-sid-5",
                model="model-b",
            )


if __name__ == "__main__":
    unittest.main()
