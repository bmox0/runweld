"""Tests for phase check bindings, run contract validation, guided build, and autonomous parallel execution."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runweld.engine.runner import TaskOrchestrator
from runweld.runners import RunnerRegistry, RunResult
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref
from runweld.workflow.spec_plan import plan_readiness
from cli_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli, satisfy_baseline


class TestRunweldPhaseBindings(unittest.TestCase):
    def test_phase_bindings_run_contract_and_execution(self) -> None:
        old_trace = os.environ.get("TRACE")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sdir = init_state_env(root)
                repo = make_repo(root)

                def data(*args, cwd=repo):
                    return json.loads(run_cli([*args, "--json"], cwd=cwd, state_dir=sdir, check=True).stdout)

                def fails(expected, *args, cwd=repo):
                    result = run_cli(list(args), cwd=cwd, state_dir=sdir, check=False)
                    assert result.returncode and expected in result.stderr, result

                (repo / "src" / "a").mkdir()
                (repo / "src" / "b").mkdir()
                (repo / "src" / "integration").mkdir()
                for side in ("a", "b"):
                    (repo / "src" / side / "value").write_text("old\n")
                    script = repo / "src" / side / "check.sh"
                    script.write_text(f'#!/bin/sh\nprintf "{side}\\n" >> "$TRACE"\ngrep -qx "{side}" src/{side}/value\n')
                    script.chmod(0o755)
                (repo / "src" / "integration" / "probe").touch()
                (repo / "scripts" / "test").write_text(
                    '#!/bin/sh\nprintf "global\\n" >> "$TRACE"\ncmp -s src/a/value src/b/value\n'
                )
                (repo / "scripts" / "wrapper").write_text("#!/bin/sh\nexec python3 -m pytest\n")
                (repo / "scripts" / "wrapper").chmod(0o755)
                git_run(["add", "."], cwd=repo)
                git_run(["commit", "-m", "Add independent components with shared protocol"], cwd=repo)
                onboard_repo(repo, state_dir=sdir)
                data("project", "onboard", "--phase-check", "scripts/wrapper", "--required-check", "scripts/test")

                start = data("task", "start", "phases", "--goal", "Update the two components and integrate")
                task = resolve_task_ref(cwd=repo, task_id="phases")
                tdir = Path(start["task_dir"])
                tree = Path(start["worktree"])
                run_path = Path(start["run_file"])
                initial_draft = run_path.read_text()
                data("clarify", "start", "phases")
                data(
                    "clarify",
                    "done",
                    "phases",
                    "--by",
                    "Owner",
                    "--words",
                    "Start planning",
                    "--result",
                    "Update both components before integration",
                )
                data("prototype", "skip", "phases", "--by", "Owner", "--words", "No prototype needed")
                (tdir / "plan.md").write_text(
                    "# Update components\n\n## Phases\n\n"
                    "### Phase 1: Update A\nAdopt the new protocol.\nTerritory: src/a\n\n"
                    "### Phase 2: Update B\nTerritory: src/b\n\n"
                    "### Phase 3: Integrate\nTerritory: src/integration\nWaits: 1, 2\n\n"
                    "## Done\n\n1. Inspect the integrated protocol — you check\n"
                )
                summary = "Update both components. The integration phase waits for both.\n"
                (tdir / "summary.md").write_text(summary)
                plan_path = tdir / "plan.md"
                plan_text = plan_path.read_text()
                # Two distinct automated scenarios must have distinct Done IDs. [planning#complete-run-contract]
                plan_path.write_text(plan_text.replace(" — you check", "") + "1. Reject incompatible protocols\n")
                fails("duplicate Done number 1", "plan", "compile", "phases")
                plan_path.write_text(plan_text)
                data("plan", "compile", "phases")

                # Empty [checks.phases] is valid; implementers choose local checks.
                review = data("plan", "review", "phases")
                assert review["contract_problems"] == [], review
                assert "(implementer-chosen local checks)" in review["execution_summary"], review["execution_summary"]
                config = data("task", "config", "show", "phases")
                assert config.get("contract_problems") == [], config.get("contract_problems")
                assert data("task", "config", "check", "phases")["ok"] is True
                assert not plan_readiness(tdir, load_state(task))["ready_for_approval"]
                approval = ("plan", "approve", "phases", "--by", "Owner", "--words", "Ship it", "--revision")

                a = "./src/a/check.sh"
                b = "./src/b/check.sh"
                integration = "test -f src/integration/probe"
                local = (
                    initial_draft.replace(
                        "[checks.phases]\n",
                        f'[checks.phases]\n"1" = ["{a}"]\n"2" = ["{b}"]\n"3" = ["{integration}"]\n',
                    )
                    .replace(
                        "[checks.rationale]\n",
                        '[checks.rationale]\n"1" = "Check the A protocol with src/a/check.sh"\n'
                        '"2" = "Check the B protocol with src/b/check.sh"\n',
                    )
                    .replace(
                        "[requirements]\n",
                        '[requirements]\n"protocol" = "Seed a matching pair in the fixture data directory"\n',
                    )
                )

                # Explicit bad [checks.phases] and [checks.rationale] entries are still rejected.
                run_path.write_text(local.replace(f'"1" = ["{a}"]', '"1" = ["./scripts/wrapper && test -f README.md"]'))
                blocked = data("plan", "review", "phases")["contract_problems"]
                assert len(blocked) == 1 and "runs a global check" in blocked[0], blocked

                for replacement, expected in (
                    ('"1" = ["./scripts/wrapper"]', "runs a global check"),
                    ('"1" = ["echo passed"]', "does not verify anything"),
                    ('"1" = ["test -f src/b/value"]', "another phase's territory"),
                    (f'"1" = ["{a}"]\n"8" = ["{a}"]', "unknown Phase 8"),
                ):
                    run_path.write_text(local.replace(f'"1" = ["{a}"]', replacement))
                    bad = data("plan", "review", "phases")
                    assert any(expected in p for p in bad["contract_problems"]), bad
                    assert "approve_command" not in bad, bad
                    fails("incomplete-run-contract", *approval, bad["revision"])

                run_path.write_text(
                    local.replace(
                        '"2" = "Check the B protocol with src/b/check.sh"\n',
                        '"2" = "Check the B protocol with src/b/check.sh"\n"8" = "Orphan rationale"\n',
                    )
                )
                bad_rat = data("plan", "review", "phases")
                assert any("unknown Phase 8" in p for p in bad_rat["contract_problems"]), bad_rat
                fails("incomplete-run-contract", *approval, bad_rat["revision"])

                run_path.write_text(re.sub(r"^required = .*", "required = []", local, flags=re.M))
                bad = data("plan", "review", "phases")
                assert "scripts/test" in bad["project_requirements"]["required"], bad
                assert any("mandatory project check 'scripts/test'" in p for p in bad["contract_problems"]), bad
                assert data("task", "config", "show", "phases")["contract_problems"] == bad["contract_problems"]
                fails(bad["contract_problems"][0], "task", "config", "check", "phases")
                fails("incomplete-run-contract", *approval, bad["revision"])
                run_path.write_text(local)
                satisfy_baseline("phases", cwd=repo, state_dir=sdir)
                approved = data("plan", "review", "phases")
                assert not approved["contract_problems"] and "approve_command" in approved, approved
                assert approved["phase_bindings"][2]["waits"] == [1, 2], approved
                assert "Seed a matching pair" in approved["execution_summary"]
                assert (tdir / "summary.md").read_text() == summary
                data(*approval, approved["revision"])

                run_path.write_text(re.sub(r"^required = .*", "required = []", local, flags=re.M))
                assert data("plan", "review", "phases")["contract_problems"] == bad["contract_problems"]
                checked = data("task", "config", "check", "phases")
                assert (
                    checked["ok"] and checked["drifted"] and checked["config"]["checks"]["required"] == ["scripts/test"]
                ), checked
                assert checked["assignments"] == approved["assignments"], checked
                run_path.write_text(local)

                # Guided Build uses the frozen assignments, and a note cannot bypass Waits. [build#phase-done-checked]
                approved_plan = plan_path.read_text()
                plan_path.write_text(approved_plan.replace("Update A", "Amended A"))
                data("plan", "compile", "phases")
                fails("plan-revision-unapproved", "build", "phase", "start", "1", "phases", cwd=tree)
                plan_path.write_text(approved_plan)
                data("plan", "compile", "phases")
                fails("phase-blocked", "build", "phase", "start", "3", "phases", "--note", "integration", cwd=tree)
                data("build", "phase", "start", "1", "phases", cwd=tree)
                run_path.write_text(local.replace(a, "test -f src/a/value"))
                amended = data("plan", "review", "phases")
                assert any("already started" in p for p in amended["contract_problems"]), amended
                fails("incomplete-run-contract", *approval, amended["revision"])
                brief = Path(data("build", "phase", "brief", "1", "phases", cwd=tree)["brief"]).read_text()
                assert f"**Phase checks:** {a}" in brief and b not in brief, brief
                report = (
                    "build",
                    "phase",
                    "report",
                    "1",
                    "phases",
                    "--became",
                    "Updated A",
                    "--commit",
                    git_run(["rev-parse", "HEAD"], cwd=tree),
                )
                # Unwaited sibling targets, no-op checks, and zero checks are rejected; adapted local checks are accepted.
                fails("bad-phase-check", *report, "--check", "test -f src/b/value", "passed", cwd=tree)
                fails("bad-phase-check", *report, "--check", "echo passed", "passed", cwd=tree)
                fails("missing-phase-checks", *report, cwd=tree)
                data(*report, "--check", "test -f src/a/value", "passed", cwd=tree)
                data(*report, "--check", a, "failed: A retains the old protocol", cwd=tree)
                fails("did not pass", "build", "phase", "done", "1", "phases", cwd=tree)
                run_path.write_text(local)

                # Record A's red and green outcomes in the guided workflow.
                trace = root / "invocations"
                os.environ["TRACE"] = str(trace)
                assert subprocess.run(a, cwd=tree).returncode
                (tree / "src" / "a" / "value").write_text("a\n")
                git_run(["add", "src/a/value"], cwd=tree)
                git_run(["commit", "-m", "Change A protocol"], cwd=tree)
                subprocess.run(a, cwd=tree, check=True)
                head = git_run(["rev-parse", "HEAD"], cwd=tree)
                data(*report[:-1], head, "--check", a, "passed", cwd=tree)
                # A later owned commit requires fresh evidence even when it was omitted from the report. [build#phase-done-checked]
                (tree / "src/a/value").write_text("broken\n")
                git_run(["commit", "-am", "Break A protocol after its checks"], cwd=tree)
                assert subprocess.run(a, cwd=tree).returncode
                fails("stale-phase-report", "build", "phase", "done", "1", "phases", cwd=tree)
                assert load_state(task)["plan"]["phases"][0]["report"]["commits"] == [head]
                (tree / "src/a/value").write_text("a\n")
                git_run(["commit", "-am", "Restore A protocol"], cwd=tree)
                subprocess.run(a, cwd=tree, check=True)
                data(*report[:-1], head, "--check", a, "passed", cwd=tree)
                data("build", "phase", "start", "2", "phases", cwd=tree)
                (tree / "src/b/value").write_text("b\n")
                git_run(["commit", "-am", "Change B protocol"], cwd=tree)
                # The report revision must stay in history, even when the rewritten commit belongs to B. [build#phase-done-checked]
                subprocess.run(a, cwd=tree, check=True)
                data(*report[:-1], head, "--check", a, "passed", cwd=tree)
                git_run(["commit", "--amend", "-m", "Update B protocol"], cwd=tree)
                fails("stale-phase-report", "build", "phase", "done", "1", "phases", cwd=tree)
                subprocess.run(a, cwd=tree, check=True)
                data(*report[:-1], head, "--check", a, "passed", cwd=tree)
                # Sibling commits can still advance HEAD without invalidating A's result. [build#parallel-phase-execution]
                (tree / "src/b/value").write_text("b-again\n")
                git_run(["commit", "-am", "Refine B protocol"], cwd=tree)
                data("build", "phase", "done", "1", "phases", cwd=tree)

                # Recompiling cannot transfer completed evidence to different work. [planning#complete-run-contract]
                for revised in (
                    approved_plan.replace("Update A", "Update C").replace("Territory: src/a", "Territory: src/c"),
                    approved_plan.replace("Adopt the new protocol.", "Keep the original protocol."),
                    approved_plan.replace("Territory: src/a", "Territory: src/a\nWaits: 2"),
                ):
                    plan_path.write_text(revised)
                    fails("started-phase-changed", "plan", "compile", "phases")
                plan_path.write_text(approved_plan.replace("Phase 3: Integrate", "Phase 3: Integrate both components"))
                data("plan", "compile", "phases")
                data(*approval, data("plan", "review", "phases")["revision"])
                assert load_state(task)["plan"]["phases"][0]["status"] == "done"
                trace.unlink()

                other = data("task", "start", "autonomous", "--goal", "Update both components again")
                other_task = resolve_task_ref(cwd=repo, task_id="autonomous")
                other_tree = Path(other["worktree"])
                other_run = Path(other["run_file"])
                external_plan = root / "external.md"
                external_plan.write_text((tdir / "plan.md").read_text().replace(" — you check", ""))
                imported = data(
                    "plan", "import", "autonomous", "--plan", str(external_plan), "--summary", str(tdir / "summary.md")
                )
                assert imported["contract_problems"] == [] and not imported["ready_for_approval"], imported
                fails("plan-import-pending", "plan", "review", "autonomous")
                runner = RunnerRegistry()
                runner.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities()))
                orchestrator = TaskOrchestrator(registry=runner)

                def worker_path(ref, attempt_id):
                    return ref.task_dir / f"fake-result-{attempt_id}.json"

                async def work(ref, attempt, request, _on_event):
                    if attempt["role"] == "planner":
                        assert request.cwd == other_tree
                        assert (
                            "Project execution catalog" in request.prompt
                            or "repair" in attempt["subkey"]
                            or "Phase 1" in request.prompt
                        )
                        result = {"action": "ready_for_plan_gate", "reply": "Ready for the gate.", "stage_action": "ready"}
                    else:
                        n = int(attempt["subkey"].split("-")[-1])
                        if n < 3:
                            assert request.cwd != other_tree and request.cwd.name == f"phase-{n}", request.cwd
                        else:
                            assert request.cwd == other_tree, request.cwd
                        assert attempt["role"] == "implementer" and request.model == "gpt-5-mini"
                        cmd = (a, b, integration)[n - 1]
                        if n == 2:
                            assert "**Phase checks:** choose local check(s) covering territory" in request.prompt, request.prompt
                        else:
                            assert f"**Phase checks:** {cmd}" in request.prompt, request.prompt
                        assert all(other_cmd not in request.prompt for other_cmd in (a, b, integration) if other_cmd != cmd)
                        if n < 3:
                            name = ("a", "b")[n - 1]
                            path = f"src/{name}/value"
                            assert subprocess.run(shlex.split(cmd), cwd=request.cwd).returncode, cmd
                            (request.cwd / path).write_text(f"{name}\n")
                        else:
                            assert [p["status"] for p in load_state(ref)["plan"]["phases"][:2]] == ["done", "done"]
                            path = "src/integration/probe"
                            (request.cwd / path).write_text("Read both components\n")
                        subprocess.run(shlex.split(cmd), cwd=request.cwd, check=True)
                        git_run(["add", path], cwd=request.cwd)
                        git_run(["commit", "-m", f"Complete phase {n}"], cwd=request.cwd)
                        reported_checks = {cmd: "passed"}
                        if n == 1:
                            reported_checks["test -f src/a/value"] = "passed"
                        result = {
                            "status": "done",
                            "became": f"Phase {n} updated",
                            "checks": reported_checks,
                            "commits": [git_run(["rev-parse", "HEAD"], cwd=request.cwd)],
                        }
                    worker_path(ref, attempt["id"]).write_text(
                        json.dumps({"output_head": git_run(["rev-parse", "HEAD"], cwd=request.cwd)})
                    )
                    return RunResult(ok=True, text=json.dumps(result))

                fake_worker = SimpleNamespace(run_worker=work, worker_result_path=worker_path)
                with patch.dict(sys.modules, {"runweld.engine.worker": fake_worker}):
                    # Explicit bad [checks.phases] still blocks Planner readiness.
                    other_run.write_text(
                        local.replace(f'"1" = ["{a}"]', '"1" = ["./scripts/wrapper"]')
                    )
                    incomplete = asyncio.run(orchestrator._draft_stage_turn(other_task, "Inspect the imported plan."))
                    assert not incomplete["ready_for_approval"] and "runs a global check" in incomplete["error"], incomplete
                    assert not load_state(other_task)["plan"]["imported"]["processed"]

                    # Partial [checks.phases] (omitting Phase 2) with [requirements] is valid.
                    partial_local = local.replace(f'"2" = ["{b}"]\n', "")
                    other_run.write_text(partial_local)
                    satisfy_baseline("autonomous", cwd=repo, state_dir=sdir)
                    prepared = asyncio.run(
                        orchestrator._draft_stage_turn(other_task, "The run contract is ready.")
                    )
                    assert prepared["ready_for_approval"], prepared
                    review_data = data("plan", "review", "autonomous")
                    assert review_data["contract_problems"] == [], review_data
                    assert "verification" not in review_data, review_data
                    display = review_data["execution_summary"]
                    assert "Seed a matching pair" in display, display
                    assert "(implementer-chosen local checks)" in display, display

                    # Legacy [verification] / [verification."N"] sections in run.toml are rejected.
                    for bad_block in (
                        "\n[verification]\n",
                        '\n[verification."1"]\nhint = "Verify protocol"\n',
                    ):
                        other_run.write_text(partial_local + bad_block)
                        fails("verification", "plan", "review", "autonomous")
                        fails("verification", "task", "config", "check", "autonomous")
                    other_run.write_text(partial_local)
                    data(
                        "plan",
                        "approve",
                        "autonomous",
                        "--by",
                        "Owner",
                        "--words",
                        "Start Build",
                        "--revision",
                        prepared["revision"],
                    )
                    for _ in range(3):
                        outcome = asyncio.run(
                            orchestrator._drive_build_step(other_task, load_state(other_task), asyncio.Event())
                        )
                        assert outcome == "continue", orchestrator._last_errors

                reviewed = load_state(other_task)
                assert reviewed["stage"] == "review", reviewed["stage"]
                assert trace.read_text().splitlines() == ["a", "a", "b", "b"], trace.read_text()
                acquired, _ = db.acquire_task_lease(other_task.pk, owner_pid=os.getpid(), worktree_path=str(other_tree))
                assert acquired
                try:
                    assert asyncio.run(orchestrator._drive_review_step(other_task, reviewed, asyncio.Event())) == "continue"
                finally:
                    db.release_task_lease(other_task.pk, owner_pid=os.getpid())
                cycle = load_state(other_task)["review"]["cycles"][-1]
                outcomes = {check["cmd"]: check["exit_code"] for check in cycle["checks"]}
                assert outcomes == {"scripts/check": 0, "scripts/test": 1}, outcomes
                assert trace.read_text().splitlines() == ["a", "a", "b", "b", "global"], trace.read_text()

                # Guided Review can open a check fix before automated E2E results exist. [build#checks-and-review-first]
                brief = data("review", "brief", "autonomous", cwd=other_tree)
                data(
                    "review",
                    "complete",
                    "autonomous",
                    "--assignment",
                    brief["assignment"],
                    "--range",
                    brief["range"],
                    cwd=other_tree,
                )
                actions = [item.get("command", "") for item in data("next", "autonomous", cwd=other_tree)["actions"]]
                assert "runweld review fix start autonomous" in actions, actions
                assert not any("review verify" in cmd or "judge brief" in cmd for cmd in actions), actions
                assert data("review", "fix", "start", "autonomous", cwd=other_tree)["items"][0]["kind"] == "check"
        finally:
            if old_trace is None:
                os.environ.pop("TRACE", None)
            else:
                os.environ["TRACE"] = old_trace


if __name__ == "__main__":
    unittest.main()
