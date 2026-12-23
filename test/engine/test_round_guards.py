from __future__ import annotations

from functools import partial
import json
from pathlib import Path
import tempfile
import unittest

from runweld.engine.runner import TaskOrchestrator
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from cli_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli


class RoundGuardsTest(unittest.TestCase):
    def test_round_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            task = json.loads(run_cli(
                ["task", "start", "manual-review", "--goal", "Review working history", "--json"],
                cwd=repo, state_dir=state_dir, check=True,
            ).stdout)
            tree = Path(task["worktree"])
            ref = resolve_task_ref(cwd=tree, task_id=task["id"])
            cli = partial(run_cli, cwd=tree, state_dir=state_dir)
            git = partial(git_run, cwd=tree)

            for number in range(1, 15):
                git(["commit", "--allow-empty", "-m", f"Working commit {number}"])
            checked_head = git(["rev-parse", "HEAD"])
            with mutate_state(ref) as st:
                st["stage"] = "review"
                st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
                st["review"]["cycles"] = [{
                    "id": 1, "round": None, "head": checked_head,
                    "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
                }]

            def record_review(exit_code="0"):
                cli(["review", "checks", "record", "--cmd", "true", "--exit", exit_code], check=True)
                brief = json.loads(cli(["review", "brief", "--json"], check=True).stdout)
                target = ["--assignment", brief["assignment"], "--range", brief["range"]]
                cli(["review", "complete", *target], check=True)
                return target

            target = record_review()
            cli(["review", "finding", *target, "--kind", "defect", "--where", "src/app.py:1",
                 "--text", "Reviewer concern"], check=True)
            cli([
                "judge", "verdict", "round", "--report", "Two open risks", "--engine", "fixture",
                "--predicted", "round", "--note", "First judge concern", "bug",
                "--note", "Second judge concern", "bug",
                "--decide", "D1", "round", "Address the finding in the round",
            ], check=True)
            TaskOrchestrator()._record_blocker(
                ref, stage="judge", subkey="judge-c1",
                parsed={"reason": "max_auto_rounds", "question": "Continue to manual review?"},
            )
            cli(["human-gate", "note", "add", "--text", "Unrelated feedback", "--cause", "bug"], check=True)
            override = ["judge", "verdict", "pass", "--report", "Human chose manual review"]
            direct_round = cli(["build", "round", "start"])
            assert direct_round.returncode and "round-limit" in direct_round.stderr, direct_round

            # Even freshly recorded coverage cannot transfer the round-limit decision to a new HEAD.
            git(["commit", "--allow-empty", "-m", "Different checked commit"])
            with mutate_state(ref) as st:
                st["stage"] = "review"
            record_review()
            with mutate_state(ref) as st:
                st["stage"] = "judge"
            stale = cli([*override, "--decide", "D1", "let-through", "Review the finding manually"])
            assert stale.returncode and "round-limit-stale" in stale.stderr, ("build#round-limit-decision", stale)
            git(["reset", "--hard", checked_head])

            with mutate_state(ref) as st:
                st["stage"] = "review"
            cli(["review", "checks", "record", "--cmd", "true", "--exit", "1"], check=True)
            with mutate_state(ref) as st:
                st["stage"] = "judge"
            failed = cli(override)
            assert failed.returncode and "mandatory-check-failed" in failed.stderr, failed
            assert load_state(ref)["build_blocker"]["reason"] == "max_auto_rounds"
            with mutate_state(ref) as st:
                st["stage"] = "review"
            cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], check=True)
            with mutate_state(ref) as st:
                st["stage"] = "judge"

            cli(override, check=True)
            st = load_state(ref)
            assert st["build_blocker"] is None and st["judge"]["judge_rounds_streak"] == 0
            assert st["judge"]["verdicts"][-1]["decisions"] == [
                {"id": "D1", "action": "let-through", "reason": "Human chose manual review"},
            ]
            assert [(n["author"], n["status"]) for n in st["notes"]] == [
                ("judge", "superseded"), ("judge", "superseded"), ("human", "open"),
            ]
            actions = json.loads(cli(["next", "--json"], check=True).stdout)["actions"]
            assert any("judge land backup" in action.get("command", "") for action in actions), actions
            assert all(action.get("checkpoint") != "max-auto-rounds" for action in actions), actions

            cli(["judge", "land", "backup"], check=True)
            for action in (["verify"], ["accept-diff", "--note", "Skip landing"]):
                skipped = cli(["judge", "land", *action])
                assert "land-not-recorded" in skipped.stderr, ("land#checked-tree", skipped)
            record = ["judge", "land", "record", "--head", checked_head]
            unexplained = cli(record)
            assert "land-history-unexplained" in unexplained.stderr, unexplained
            cli([*record, "--summary", "Preserve the checked working commits for review"], check=True)
            cli(["judge", "land", "verify"], check=True)
            cli(["human-gate", "page", "write", "--guide", "Review the change."], check=True)
            guide = cli(["human-gate", "page", "show"], check=True).stdout
            assert all(text in guide for text in ("First judge concern", "Second judge concern", "Reviewer concern")), guide
            premature = cli(["finish", "apply"])
            assert premature.returncode, premature
            assert load_state(ref)["human_gate"]["acceptance"] is None


if __name__ == "__main__":
    unittest.main()
