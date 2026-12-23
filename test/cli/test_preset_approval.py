from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from runweld.state.store import load_state, resolve_task_ref
from cli_helpers import (
    complete_clarify,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


class PresetApprovalTest(unittest.TestCase):
    def test_preset_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=sdir)

            def run(*args, check=True):
                return run_cli(list(args), cwd=repo, state_dir=sdir, check=check)

            def data(*args):
                return json.loads(run(*args, "--json").stdout)

            def fails(code, *args):
                result = run(*args, check=False)
                assert result.returncode and code in result.stderr, result.stderr

            start = data("task", "start", "choice", "--goal", "Check executor selection", "--reviewer-model", "reviewer")
            run_file = Path(start["run_file"])
            tdir = Path(start["task_dir"])
            task = resolve_task_ref(cwd=repo, task_id="choice")
            approved_model = "gpt-5-mini"

            # Task start shows the actual pair and both Reviewer exceptions. [run#task-model-tiers]
            by_role = {(row["role"], row["scope"]): row for row in start.get("assignments", [])}
            assert len(by_role) == 10, "task start should show all ten executor assignments"
            assert by_role[("planner", None)]["model"] == "gpt-5"
            assert by_role[("reviewer", "full")]["model"] == by_role[("reviewer", "delta")]["model"] == "reviewer"
            assert by_role[("reviewer", "full")]["tier"] == "primary"
            assert by_role[("reviewer", "delta")]["tier"] == "secondary"

            # Reset authorizes only the named reset and leaves an independently edited tier unselected. [run#executor-selection]
            original = run_file.read_text()
            run_file.write_text(original.replace(approved_model, "draft-model"))
            data("task", "config", "reset", "choice", "--role", "reviewer")
            current = data("task", "config", "show", "choice")["executor_selection"]
            assert current["state"] == "changed"
            assert [row["field"] for row in current["changes"]] == ["tiers.secondary"]
            assert current["changes"][0]["before"]["model"] == approved_model
            assert current["changes"][0]["after"]["model"] == "draft-model"
            assert load_state(task)["run"]["tiers"]["secondary"]["model"] == approved_model

            # Selection accepts only the displayed executor revision. [run#executor-selection]
            run_file.write_text(run_file.read_text().replace("draft-model", "next-model"))
            fails("selection-stale", "task", "config", "select", "choice", "-p", "work/project", "--revision", current["revision"])
            current = data("task", "config", "show", "choice")["executor_selection"]
            selection = data("task", "config", "select", "choice", "-p", "work/project", "--revision", current["revision"])
            assert selection["executor_selection"]["state"] == "selected"
            assert load_state(task)["run"]["tiers"]["secondary"]["model"] == "next-model"
            run_file.write_text(run_file.read_text().replace('target = "main"', 'target = "release"'))
            assert data("task", "config", "show", "choice")["executor_selection"]["state"] == "selected"

            # Switching presets presents the new tiers but leaves separately edited exceptions awaiting selection. [run#executor-selection]
            run_file.write_text(run_file.read_text() + '\n[executors.lander]\nmodel = "custom-lander"\n')
            run("profile", "add", "mixed", "--primary", "astra", "--primary-provider", "codex",
                "--primary-effort", "high", "--secondary", "sol", "--secondary-provider", "opencode")
            switched = data("profile", "use", "mixed", "choice")
            assert switched["executor_selection"]["state"] == "changed"
            assert [row["field"] for row in switched["executor_selection"]["changes"]] == ["executors.lander"]
            assert load_state(task)["run"]["tiers"]["primary"]["model"] == "astra"

            # Plan review includes inherited and refined execution settings and the executor diff. [planning#progressive-run-settings]
            secret = "fixture-private-value"
            secret_file = Path(data("project", "secrets", "--init")["path"])
            secret_file.write_text(f'[env]\nTOKEN = "{secret}"\n')
            complete_clarify("choice", result="Update the sample app.", cwd=repo, state_dir=sdir)
            run("prototype", "skip", "choice", "--by", "Owner", "--words", "go")
            (tdir / "plan.md").write_text(
                "# Choice\n\n## Phases\n\n### Phase 1: Update\nTerritory: src/app.py\n\n"
                "## Done\n\n1. Check the outcome.\n"
            )
            (tdir / "summary.md").write_text("Check the approved execution settings.\n")
            write_run_contract(tdir, phase_checks={1: ["test -f src/app.py"]}, verification={1: {
                "setup": "Use the sample src/app.py on the reviewed revision",
                "action": "Import greet from src.app",
                "interactions": ["Call greet without arguments"],
                "expected": "greet returns the configured greeting",
                "cleanup": "Remove the temporary Python import cache",
                "needs": [], "mocks": [],
            }})
            run("plan", "compile", "choice")
            draft = run_file.read_text().replace("[runtime]", '[runtime]\ne2e = "scripts/e2e"')
            run_file.write_text(draft)
            reviewed = data("plan", "review", "choice")
            assert secret not in json.dumps(reviewed)
            assert reviewed["executor_selection"]["state"] == "changed"
            assert reviewed["runtime"]["e2e"] == "scripts/e2e"
            assert reviewed["runtime"]["port"] is True
            assert reviewed["checks"]["full"] == ["scripts/check", "scripts/test"]
            assert reviewed["finish"]["target"] == "release"
            display = run("plan", "review", "choice").stdout
            for value in ("Reviewer Full", "Reviewer Delta", "astra (high)", "opencode", "executors.lander",
                          "scripts/check", "scripts/test", "scripts/e2e", "release"):
                assert value in display, display

            # A reviewed plan cannot approve missing or invalid executors. [run#executor-selection]
            approval = ("plan", "approve", "choice", "--by", "Owner", "--words", "approved", "--revision")
            pre_tiers = draft[:draft.index("[tiers.primary]")].replace('profile = "mixed"\n', "")
            run_file.write_text(pre_tiers + draft[draft.index("[executors.lander]"):])
            missing = data("plan", "review", "choice")
            assert not missing["executor_selection"]["assignments"] and "approve_command" not in missing
            fails("missing executor selection", *approval, missing["revision"])
            run_file.write_text(draft.replace('model = "custom-lander"', 'provider = "codex"'))
            fails("without setting model", "plan", "review", "choice")
            fails("without setting model", *approval, reviewed["revision"])
            fails("without setting model", "task", "config", "select", "choice", "--revision", current["revision"])

            run_file.write_text(draft.replace("scripts/e2e", "scripts/e2e-current"))
            satisfy_baseline("choice", cwd=repo, state_dir=sdir)
            fails("review-stale", *approval, reviewed["revision"])
            refreshed = data("plan", "review", "choice")
            accepted = data(*approval, refreshed["revision"])
            assert accepted["revision"] == refreshed["revision"]
            assert all(secret not in path.read_text() for path in Path(accepted["snapshot_dir"]).iterdir())
            frozen = load_state(task)["run"]
            assert frozen["executors"]["lander"]["model"] == "custom-lander"
            assert frozen["runtime"]["e2e"] == "scripts/e2e-current"
            assert frozen["finish"]["target"] == "release"
            fails("frozen-run-config", "task", "config", "select", "choice", "--revision", current["revision"])


if __name__ == "__main__":
    unittest.main()
