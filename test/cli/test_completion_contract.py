"""Tests for task completion contract, clarify/plan import guards, and final report retry safety."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref
from cli_helpers import complete_clarify, init_factory, init_state_env, make_repo, onboard_repo, run_cli


class TestRunweldCompletionContract(unittest.TestCase):
    def test_completion_contract_and_final_report_guards(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-closure-") as tmp:
            root = Path(tmp)
            state_dir = init_state_env(root)
            repo = make_repo(root)
            init_factory(root, "personal", state_dir=state_dir)
            onboard_repo(repo, factory_name="personal", state_dir=state_dir)
            opts = dict(cwd=repo, state_dir=state_dir)
            run_cli(["task", "start", "closure", "--goal", "Finish through the gates"], check=True, **opts)
            ref = resolve_task_ref(task_id="closure", project_slug="personal/project")

            # finish#verified-completion, planning#early-progress
            for command in (
                ["task", "complete", "closure", "--by", "Owner", "--reason", "Looks done"],
                ["clarify", "skip", "closure", "--by", "Owner", "--words", "Looks done"],
                ["skip", "closure", "--no-auto"],
            ):
                proc = run_cli(command, **opts)
                assert proc.returncode != 0, (command, proc.stdout)
                assert load_state(ref)["stage"] == "clarify"
                assert load_state(ref)["status"] == "active"
            assert db.get_final_report_meta(ref.pk) is None

            route = json.loads(run_cli(["next", "closure", "--json"], check=True, **opts).stdout)
            assert "clarify skip" not in json.dumps(route)
            external = root / "external.md"
            external.write_text("# External plan\n\nImplement the fixture.\n")
            run_cli(["task", "start", "unanswered", "--goal", "Keep open decisions"], check=True, **opts)
            run_cli(["clarify", "start", "unanswered"], check=True, **opts)
            run_cli(["clarify", "save", "unanswered", "--question", "Which file should change?"], check=True, **opts)
            refused = run_cli(["plan", "import", "unanswered", "--plan", str(external)], **opts)
            assert refused.returncode != 0 and "open-questions" in refused.stderr, refused
            other = resolve_task_ref(task_id="unanswered", project_slug="personal/project")
            assert load_state(other)["stage"] == "clarify"
            assert load_state(other)["discovery"]["clarify"]["questions"]
            assert not (other.task_dir / "imported" / "plan.md").exists()

            complete_clarify("closure", result="Agreed intent", **opts)
            run_cli(["skip", "closure", "--no-auto"], check=True, **opts)
            assert load_state(ref)["stage"] == "plan"

            # final-report#independent-retry
            cancelled = json.loads(run_cli(
                ["task", "cancel", "closure", "--by", "Owner", "--reason", "Priority changed", "--json"],
                check=True, **opts,
            ).stdout)
            before = db.get_final_report_meta(ref.pk)
            assert cancelled["outcome"]["stage"] == "plan"
            assert before["status"] == "ready" and before["mode"] == "deterministic"
            assert run_cli(["finish", "report", "closure"], **opts).returncode != 0
            assert db.get_final_report_meta(ref.pk) == before
            assert db.list_attempts(ref.pk) == []


if __name__ == "__main__":
    unittest.main()
