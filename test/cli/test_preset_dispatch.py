from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runweld.engine.runner import TaskOrchestrator
from runweld.engine.supervisor import run_supervised, stop_daemon
from runweld.errors import RunweldError
from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref
from cli_helpers import init_factory, init_state_env, make_repo, run_cli


FAKE_PLANNER = r'''
import json
import os
from pathlib import Path
import sys

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
run_file = Path(os.environ["RUNWELD_TASK_PATH"]) / "run.toml"
draft = run_file.read_text()
if "# Scout Brief" in prompt:
    assert sys.argv[sys.argv.index("-m") + 1] == "sol-edited-confirmed"
    response = {"summary": "Source checked.", "findings": []}
elif "sol-edited" not in draft:
    run_file.write_text(draft.replace("gpt-5-mini", "sol-edited"))
    response = {"action": "spawn_scouts", "reply": "Inspecting source.", "scouts": [
        {"label": "source", "focus": "Source files", "prompt": "Inspect src/"}
    ]}
else:
    assert "Keep the import intact." in prompt
    response = {"action": "ask_human", "reply": "Planning resumed.", "questions": ["Ready to continue?"]}
text = json.dumps(response)
if "-o" in sys.argv:
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(text)
print(json.dumps({"type": "item.completed", "item": {"id": "1", "type": "agent_message", "text": text}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
'''


class PresetDispatchTest(unittest.TestCase):
    def test_pending_selection_keeps_messages_without_starting_a_worker_host(self) -> None:  # run#executor-selection
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = init_state_env(root)
            repo = make_repo(root)
            init_factory(root, state_dir=state_dir)
            run_cli(["project", "onboard", "--factory", "work"], cwd=repo, state_dir=state_dir, check=True)
            for task_id in ("direct", "detached"):
                run_cli(["task", "start", task_id, "--goal", "Pick an executor first"], cwd=repo, state_dir=state_dir, check=True)

            inactive_host = root / "inactive-hc"
            inactive_host.write_text("#!/bin/sh\nexit 1\n")
            inactive_host.chmod(0o755)
            try:
                for task_id, drive in (
                    ("direct", lambda ref: asyncio.run(TaskOrchestrator().drive_task(ref, message="Keep this choice."))),
                    ("detached", lambda ref: run_supervised(ref, detach=True, message="Keep this choice.")),
                ):
                    ref = resolve_task_ref(task_id=task_id, project_slug="work/project")
                    with (
                        patch.dict(os.environ, {"RUNWELD_HC_BIN": str(inactive_host)}),
                        patch("runweld.engine.supervisor.require_hc", side_effect=RunweldError("unexpected-host", "worker host was required")),
                    ):
                        try:
                            result = drive(ref)
                        except RunweldError as exc:
                            result = {"outcome": "failed", "error": exc.message}
                    assert result["outcome"] == "waiting_human", result
                    assert result["state"] == "waiting", result
                    assert result["checkpoint"] == "executor-selection", result
                    assert db.list_attempts(ref.pk) == []
                    answers = load_state(ref)["discovery"]["clarify"]["qa"]
                    assert [entry["answer"] for entry in answers] == ["Keep this choice."], answers

                imported_plan = root / "external.md"
                imported_plan.write_text("# External plan\n\nInspect the existing CLI before changing it.\n")
                run_cli(["plan", "import", "detached", "--plan", str(imported_plan)], cwd=repo, state_dir=state_dir, check=True)
                imported = resolve_task_ref(task_id="detached", project_slug="work/project")
                result = asyncio.run(TaskOrchestrator().drive_task(imported))
                assert result["checkpoint"] == "executor-selection", result
                assert (imported.task_dir / "imported" / "plan.md").read_bytes() == imported_plan.read_bytes()
                assert not load_state(imported)["plan"]["imported"].get("processed")
                assert db.list_attempts(imported.pk) == []

                close = run_cli(
                    ["task", "cancel", "direct", "--by", "Owner", "--reason", "No longer needed", "--json"],
                    cwd=repo, state_dir=state_dir, check=True,
                )
                report = json.loads(close.stdout)["final_report"]
                ref = resolve_task_ref(task_id="direct", project_slug="work/project")
                assert report["status"] == "ready" and not report["generation_id"], report
                assert load_state(ref)["status"] == "cancelled"
                assert db.list_attempts(ref.pk) == []
            finally:
                stop_daemon()

    def test_draft_edit_pauses_subsequent_agent_attempts(self) -> None:  # run#executor-selection
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = init_state_env(root)
            repo = make_repo(root)
            init_factory(root, state_dir=state_dir)
            run_cli(["project", "onboard", "--factory", "work", "--profile", "fixture"], cwd=repo, state_dir=state_dir, check=True)
            run_cli(["task", "start", "drift", "--goal", "Inspect the source"], cwd=repo, state_dir=state_dir, check=True)
            ref = resolve_task_ref(task_id="drift", project_slug="work/project")
            fake_codex = root / "fake-codex"
            fake_codex.write_text("#!/usr/bin/env python3\n" + FAKE_PLANNER)
            fake_codex.chmod(0o755)
            orchestrator = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)})
            try:
                result = asyncio.run(orchestrator.drive_task(ref, prep=True))
                assert result["outcome"] == "waiting_human" and result["checkpoint"] == "executor-selection", result
                attempts = db.list_attempts(ref.pk)
                assert [(a["role"], a["model"], a["status"]) for a in attempts] == [("planner", "gpt-5", "done")], attempts
                assert not attempts[0]["applied_at"], attempts

                result = asyncio.run(orchestrator.drive_task(ref, message="Keep the import intact."))
                assert result["checkpoint"] == "executor-selection", result
                assert db.list_attempts(ref.pk) == attempts

                run_file = ref.task_dir / "run.toml"
                run_file.write_text(run_file.read_text().replace("sol-edited", "sol-edited-confirmed"))
                selection = json.loads(run_cli(["next", "drift", "--json"], cwd=repo, state_dir=state_dir, check=True).stdout)
                revision = selection["executor_selection"]["revision"]
                run_cli(["task", "config", "select", "drift", "--revision", revision], cwd=repo, state_dir=state_dir, check=True)
                result = asyncio.run(orchestrator.drive_task(ref, prep=True))
                assert result.get("questions") == ["Ready to continue?"], result
                attempts = db.list_attempts(ref.pk)
                assert [(a["role"], a["model"]) for a in attempts] == [
                    ("planner", "gpt-5"), ("scout", "sol-edited-confirmed"), ("planner", "gpt-5"),
                ], attempts
                assert all(a["applied_at"] for a in attempts), attempts
                answers = load_state(ref)["discovery"]["clarify"]["qa"]
                assert [entry["answer"] for entry in answers] == ["Keep the import intact."], answers
            finally:
                stop_daemon()


if __name__ == "__main__":
    unittest.main()
