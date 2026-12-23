"""CLI tests for task executor selection, staleness rejection, and role overrides."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import tempfile
import unittest

from cli_helpers import init_state_env, make_repo, run_cli

from runweld.state.store import load_state, resolve_task_ref


class ExecutorSelectionTests(unittest.TestCase):
    def test_executor_selection_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)

            def cli(*args: str) -> str:
                return run_cli(list(args), cwd=repo, state_dir=sdir, check=True).stdout

            def data(*args: str):
                return json.loads(cli(*args, "--json"))

            def add_profile(name: str, primary_provider: str, secondary_provider: str) -> None:
                data(
                    "profile",
                    "add",
                    name,
                    "--primary",
                    "astra",
                    "--primary-provider",
                    primary_provider,
                    "--primary-effort",
                    "high",
                    "--secondary",
                    "sol",
                    "--secondary-provider",
                    secondary_provider,
                )

            data("factory", "init", "work", str(tmp / "factory"))
            data("project", "onboard")
            add_profile("gpt", "codex", "codex")
            add_profile("gemini", "gemini", "gemini")
            add_profile("mixed", "codex", "gemini")
            draft = data("task", "start", "choice", "--goal", "Choose an executor")
            run_file = Path(draft["run_file"])

            # Pending selection is one next action and keeps manual discovery and import available. [run#executor-selection]
            pending = data("next", "choice")
            asks = [row for row in pending["actions"] if row["kind"] == "ask"]
            assert [row["checkpoint"] for row in asks] == ["executor-selection"], pending["actions"]
            assert pending["display_status"]["outcome"] == "waiting_human", pending["display_status"]
            assert data("task", "status", "choice")["display_status"]["outcome"] == "waiting_human"
            commands = [row.get("command", "") for row in pending["actions"]]
            assert any(cmd.startswith("runweld clarify start ") for cmd in commands), commands
            assert any(cmd.startswith("runweld plan import ") for cmd in commands), commands
            assert not any(cmd.startswith("runweld run ") for cmd in commands), commands

            # Provider matching uses the catalog's resolved providers, and exposes every eligible command. [run#executor-selection]
            selection = pending["executor_selection"]
            assert selection["state"] == "pending" and not selection["assignments"], selection
            assert {opt["profile"]: opt["provider"] for opt in selection["options"]} == {
                "gpt": "codex",
                "gemini": "gemini",
                "mixed": None,
            }, selection
            gpt = next(opt for opt in selection["options"] if opt["profile"] == "gpt")
            assert "profile use gpt choice" in gpt["command"], gpt
            assert {(row["scope"], row["model"]) for row in gpt["assignments"] if row["role"] == "reviewer"} == {
                ("full", "astra"),
                ("delta", "sol"),
            }, gpt
            text = cli("next", "choice")
            assert "Primary  codex / astra / high" in text and "Secondary  gemini / sol" in text, text
            assert "Project: work/project" in text and "profile use gpt choice -p work/project" in text, text
            add_profile("gpt-economy", "codex", "codex")
            selection = data("next", "choice")["executor_selection"]
            assert [opt["profile"] for opt in selection["options"] if opt["provider"] == "codex"] == [
                "gpt",
                "gpt-economy",
            ]

            # A displayed option must still describe the preset and draft exceptions when selected. [run#executor-selection]
            def reject_stale(option) -> None:
                ref = resolve_task_ref(cwd=repo, task_id="choice")
                before, state = run_file.read_bytes(), load_state(ref)
                result = run_cli(shlex.split(option["command"])[1:], cwd=repo, state_dir=sdir)
                assert result.returncode != 0 and "selection-stale" in result.stderr, result
                assert "runweld next choice -p work/project" in result.stderr, result.stderr
                assert run_file.read_bytes() == before and load_state(ref) == state

            add_profile("gpt", "gemini", "gemini")
            reject_stale(gpt)
            gpt = next(opt for opt in data("next", "choice")["executor_selection"]["options"] if opt["profile"] == "gpt")
            run_file.write_text(run_file.read_text() + '\n[executors.reporter]\nmodel = "new-reporter"\n')
            reject_stale(gpt)
            gpt = next(opt for opt in data("next", "choice")["executor_selection"]["options"] if opt["profile"] == "gpt")

            # Task selection pins both Reviewer ranges and ignores non-executor draft edits. [run#executor-selection]
            chosen = data(*shlex.split(gpt["command"])[1:])
            assert chosen["assignments"] == gpt["assignments"]
            selected = data("next", "choice")["executor_selection"]
            assert selected["state"] == "selected", selected
            assert selected["assignments"] == gpt["assignments"]
            text = cli("next", "choice")
            assert "Reviewer Full" in text and "Reviewer Delta" in text
            data(
                "profile",
                "add",
                "gpt",
                "--primary",
                "different",
                "--primary-provider",
                "codex",
                "--secondary",
                "different-small",
                "--secondary-provider",
                "codex",
            )
            assert data("next", "choice")["executor_selection"] == selected
            run_file.write_text(run_file.read_text().replace("phase = []", 'phase = ["make test"]'))
            assert data("next", "choice")["executor_selection"]["revision"] == selected["revision"]

            # A single role change is shown before a new selection can be accepted. [run#executor-selection]
            run_file.write_text(run_file.read_text() + '\n[executors.scout]\nmodel = "new-scout"\n')
            changed = data("next", "choice")
            selection = changed["executor_selection"]
            assert selection["state"] == "changed" and selection["revision"] != selected["revision"], selection
            assert selection["changes"] == [{"field": "executors.scout", "before": None, "after": {"model": "new-scout"}}]
            assert changed["display_status"]["outcome"] == "waiting_human", changed["display_status"]
            assert f"--revision {selection['revision']}" in changed["actions"][0]["command"]
            assert "new-scout" in cli("next", "choice")

            # An invalid draft explains how to check the config before offering a run. [run#executor-profiles-and-roles]
            run_file.write_text(run_file.read_text() + "\n[invalid\n")
            invalid = data("next", "choice")
            assert invalid["actions"][0]["kind"] == "wait", invalid["actions"]
            assert "run.toml" in invalid["actions"][0]["summary"]
            assert "task config check choice -p work/project" in invalid["actions"][0]["command"]
            assert not any(row.get("command", "").startswith("runweld run ") for row in invalid["actions"])


if __name__ == "__main__":
    unittest.main()
