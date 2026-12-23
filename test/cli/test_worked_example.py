import json
from pathlib import Path
import tempfile
import tomllib
import unittest

from runweld.state.store import format_task_run_toml, read_task_run_toml
from cli_helpers import (
    complete_clarify,
    git_run,
    init_factory,
    init_state_env,
    make_repo,
    run_cli,
    satisfy_baseline,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class WorkedExampleTests(unittest.TestCase):
    def test_worked_example_contract(self):
        workflow = REPO_ROOT / "resources" / "workflow"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = init_state_env(root)
            repo = make_repo(root)
            init_factory(root, state_dir=state)
            (repo / "package.json").write_text(json.dumps({"scripts": {
                "test": "vitest run", "lint": "eslint", "typecheck": "tsc --noEmit",
            }}))
            git_run(["add", "package.json"], cwd=repo)
            git_run(["commit", "-m", "Declare the worked example checks"], cwd=repo)

            def data(*args):
                return json.loads(run_cli([*args, "--json"], cwd=repo, state_dir=state, check=True).stdout)

            onboarding = (
                "project", "onboard", "--factory", "work", "--data-dir", "--port",
                "--required-check", "pnpm test", "--required-check", "pnpm lint",
                "--required-check", "pnpm typecheck",
                "--capability", "electron=Launch the local app with remote debugging",
                "--capability", "profiles=Use disposable app profiles",
            )
            preview = data(*onboarding, "--check")
            assert preview["check_audit"], preview
            data(*onboarding)
            project = data("project", "show")
            assert "electron" in project["settings"]["capabilities"], project
            task = data("task", "start", "shortcuts", "--goal", "Rebind keyboard shortcuts",
                        "--primary", "gpt-6.3-astra", "--primary-provider", "codex", "--primary-effort", "high",
                        "--secondary", "gpt-6.2-sol", "--secondary-provider", "codex", "--secondary-effort", "high")
            complete_clarify("shortcuts", result="Edit shortcuts in Settings", cwd=repo, state_dir=state)
            data("prototype", "skip", "shortcuts", "--by", "Owner", "--words", "Use the worked plan")
            task_dir = Path(task["task_dir"])
            run_file = task_dir / "run.toml"
            run_file.write_bytes((workflow / "run-file/references/example.run.toml").read_bytes())
            for source, dest in (("example.md", "plan.md"), ("resume.example.md", "summary.md")):
                (task_dir / dest).write_bytes((workflow / "plan/references" / source).read_bytes())

            # The exact shipped plan, summary and run file form an approvable draft. [planning#complete-run-contract]
            data("plan", "compile", "shortcuts")
            data("task", "config", "check", "shortcuts")
            satisfy_baseline("shortcuts", cwd=repo, state_dir=state)
            review = data("plan", "review", "shortcuts")
            assert not review["contract_problems"], review["contract_problems"]
            assert [item["phase"] for item in review["phase_bindings"]] == [1, 2, 3], review["phase_bindings"]
            assert set(review["verification"]) == {"1", "2", "3", "4", "5"}, review["verification"]
            assert len({tuple(commands) for commands in review["checks"]["phases"].values()}) == 3
            assert "approve_command" in review, review

            run, _ = read_task_run_toml(task_dir)
            run_file.write_text(format_task_run_toml(run))
            assert tomllib.loads(run_file.read_text())["verification"] == run["verification"]
            assert read_task_run_toml(task_dir)[0] == run
            assert data("plan", "review", "shortcuts")["revision"] == review["revision"]
            data("plan", "approve", "shortcuts", "--revision", review["revision"], "--by", "Owner", "--words", "Use this run")
            assert data("next", "shortcuts")["stage"] == "build"


if __name__ == "__main__":
    unittest.main()
