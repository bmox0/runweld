from __future__ import annotations

import json
from pathlib import Path
import tempfile
import tomllib
import unittest

from runweld.state.store import load_state, resolve_task_ref
from cli_helpers import git_run, init_state_env, make_repo, run_cli


class ProfileCliTest(unittest.TestCase):
    def test_profile_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)

            def data(*args):
                return json.loads(run_cli([*args, "--json"], cwd=repo, state_dir=sdir, check=True).stdout)

            def fails(error, *args):
                result = run_cli(list(args), cwd=repo, state_dir=sdir)
                assert result.returncode and error in result.stderr, result.stderr

            # A factory can start empty and onboarding can leave executor selection pending. [run#executor-profiles-and-roles]
            factory = data("factory", "init", "work", str(tmp / "factory"))
            factory_file = Path(factory["config"])
            assert "executors" not in factory["settings"], factory
            assert "executors" not in tomllib.loads(factory_file.read_text())
            assert not data("profile", "list")["profiles"]
            preview = data("project", "onboard", "--check")
            assert "executor profile selection" in preview["pending"], preview
            project = data("project", "onboard")
            project_file = Path(project["config"])
            assert "profile" not in project["settings"] and "tiers" not in project["settings"]
            pending = data("task", "start", "pending", "--goal", "Choose later")
            assert data("task", "config", "check", "pending")["ok"]
            pending_ref = resolve_task_ref(cwd=repo, task_id="pending")
            assert "tiers" not in load_state(pending_ref)["run"]

            # Complete pairs round-trip independently and incomplete replacements leave the file intact. [run#executor-profiles-and-roles]
            mixed_flags = (
                "--primary", "astra", "--primary-provider", "codex", "--primary-effort", "high",
                "--secondary", "sol", "--secondary-provider", "opencode", "--secondary-effort", "low",
            )
            mixed = {
                "primary": {"provider": "codex", "model": "astra", "effort": "high"},
                "secondary": {"provider": "opencode", "model": "sol", "effort": "low"},
            }
            data("profile", "add", "mixed", *mixed_flags)
            data("profile", "add", "other", "--primary", "main", "--primary-provider", "codex",
                 "--secondary", "small", "--secondary-provider", "codex")
            assert data("profile", "list")["profiles"]["mixed"] == mixed
            assert tomllib.loads(factory_file.read_text())["profiles"]["mixed"] == mixed
            before = factory_file.read_text()
            fails("--secondary", "profile", "add", "mixed", "--primary", "broken", "--primary-provider", "codex")
            assert factory_file.read_text() == before

            # Task selection pins assignments, keeps exceptions and leaves project settings intact. [run#task-model-tiers]
            data("project", "onboard", "--profile", "other", "--judge-model", "project-judge")
            inherited = data("task", "start", "inherited", "--goal", "Inherit project selection", "--reviewer-model", "review")
            task_ref = resolve_task_ref(cwd=repo, task_id="inherited")
            run_file = Path(inherited["run_file"])
            previous = tomllib.loads(run_file.read_text())
            project_before = project_file.read_text()
            data("profile", "use", "mixed", "inherited")
            updated = tomllib.loads(run_file.read_text())
            assert updated == {**previous, "profile": "mixed", "tiers": mixed}
            assert load_state(task_ref)["run"]["tiers"] == mixed
            assert project_file.read_text() == project_before
            assert data("task", "executors", "inherited")["roles"]["judge"]["model"] == "project-judge"
            assert data("task", "executors", "inherited")["roles"]["reviewer"]["model"] == "review"
            guarded = data("task", "start", "guarded", "--goal", "Keep a provider exception", "--scout-provider", "codex")
            guarded_file = Path(guarded["run_file"])
            before = guarded_file.read_text()
            fails("without setting model", "profile", "use", "mixed", "guarded")
            assert guarded_file.read_text() == before
            guarded_ref = resolve_task_ref(cwd=repo, task_id="guarded")
            assert load_state(guarded_ref)["run"]["profile"] == "other"

            data("profile", "use", "mixed", "pending")
            assert tomllib.loads(Path(pending["run_file"]).read_text())["tiers"] == mixed

            # One-off pairs take precedence without copying the project profile reference. [run#task-model-tiers]
            one_off = data("task", "start", "one-off", "--goal", "Use independent providers", *mixed_flags)
            config = tomllib.loads(Path(one_off["run_file"]).read_text())
            assert config["tiers"] == mixed and "profile" not in config
            assert config["executors"]["judge"]["model"] == "project-judge"
            fails("--profile", "task", "start", "invalid", "--goal", "Conflicting selection", *mixed_flags, "--profile", "mixed")
            assert not git_run(["branch", "--list", "runweld/invalid"], cwd=repo)
            fails("--factory", "profile", "use", "mixed", "--factory")
            data("profile", "use", "mixed", "--project")
            assert tomllib.loads(project_file.read_text())["profile"] == "mixed"


if __name__ == "__main__":
    unittest.main()
