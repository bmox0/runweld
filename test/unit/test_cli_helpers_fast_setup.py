"""Tests for in-process fast setup helpers in `test/helpers/cli_helpers.py`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from cli_helpers import (
    BIN_RUNWELD,
    complete_clarify,
    git_run,
    init_factory,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)
from runweld.state import db


def _write_plan_and_compile(repo: Path, task_id: str, state_dir: Path, *, phase_checks: dict) -> Path:
    proj = db.get_project_by_checkout(repo.resolve())
    assert proj is not None
    task_ref, _ = db.get_task(proj.id, task_id)
    (task_ref.task_dir / "plan.md").write_text(
        "# Plan\n\n## Goal\nFast fixture check\n\n## Phases\n\n"
        "### Phase 1: Update app\nTerritory: `src/app.py`\n- update greet\n\n"
        "## Done\n1. Confirm greet output\n",
        encoding="utf-8",
    )
    write_run_contract(
        task_ref.task_dir,
        phase_checks=phase_checks,
        verification={
            "1": {
                "setup": "Clean repo",
                "action": "Call greet()",
                "expected": "Returns greeting",
                "cleanup": "None",
                "interactions": [],
                "needs": [],
                "mocks": [],
            }
        },
    )
    run_cli(["plan", "compile", task_id], cwd=repo, state_dir=state_dir, check=True)
    return task_ref.worktree


class CliHelpersFastSetupTests(unittest.TestCase):
    def test_in_process_helpers_preserve_env_cwd_and_match_cli_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            outer_state = (tmp / "outer-state").resolve()
            outer_state.mkdir()
            sdir = (tmp / "helper-state").resolve()
            sdir.mkdir()
            repo = make_repo(tmp)

            saved_env = os.environ.copy()
            saved_cwd = os.getcwd()
            try:
                os.environ["RUNWELD_STATE_DIR"] = str(outer_state)
                os.environ["HERDR_SENTINEL"] = "keep-outer"
                os.environ["RUNWELD_SUPERVISOR_REQUEST"] = "req-outer"
                os.environ["CUSTOM_OUTER_VAR"] = "untouched"
                expected_env = os.environ.copy()

                fdir = init_factory(tmp, "work", state_dir=sdir)
                self.assertEqual(os.getcwd(), saved_cwd)
                self.assertEqual(os.environ, expected_env)
                self.assertTrue((fdir / "factory.toml").is_file())

                onboard_repo(repo, factory_name="work", state_dir=sdir)
                self.assertEqual(os.getcwd(), saved_cwd)
                self.assertEqual(os.environ, expected_env)
                self.assertEqual(git_run(["status", "--porcelain"], cwd=repo), "")
                self.assertFalse((repo / "runweld.lock").exists())
                self.assertFalse((repo / ".runweld").exists())

                run_cli(["task", "start", "fast-t", "--goal", "Fast fixture check"], cwd=repo, state_dir=sdir, check=True)
                complete_clarify("fast-t", result="Confirmed scope", cwd=repo, state_dir=sdir)
                self.assertEqual(os.getcwd(), saved_cwd)
                self.assertEqual(os.environ, expected_env)

                run_cli(
                    ["prototype", "skip", "fast-t", "--by", "Fixture", "--words", "skip"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )

                # Switch outer RUNWELD_STATE_DIR briefly only for helper DB lookup in _write_plan_and_compile
                os.environ["RUNWELD_STATE_DIR"] = str(sdir)
                worktree = _write_plan_and_compile(
                    repo,
                    "fast-t",
                    sdir,
                    phase_checks={"1": ["scripts/check", "python3 src/future_file.py"]},
                )
                os.environ["RUNWELD_STATE_DIR"] = str(outer_state)

                # Satisfy baseline using inferred task from worktree cwd + custom env override
                bl = satisfy_baseline(
                    cwd=worktree,
                    state_dir=sdir,
                    env={"BASELINE_TEMP_FLAG": "1"},
                )
                self.assertEqual(os.getcwd(), saved_cwd)
                self.assertEqual(os.environ, expected_env)
                self.assertEqual(bl["status"], "passed")
                self.assertFalse(bl["blocks_approval"])
                self.assertTrue(bl["env"]["probed_tools"])
                self.assertIsNotNone(bl["updated_at"])

                step_statuses = {s["command"]: s["status"] for s in bl["steps"] if s.get("command")}
                self.assertEqual(step_statuses.get("scripts/check"), "passed")
                self.assertEqual(step_statuses.get("python3 src/future_file.py"), "not_applicable")

                # Verify real CLI subprocess sees the exact same baseline status and shape
                cli_bl = json.loads(
                    run_cli(
                        ["plan", "baseline", "status", "fast-t", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )["baseline"]
                self.assertEqual(set(bl.keys()), set(cli_bl.keys()))
                self.assertEqual(bl["status"], cli_bl["status"])
                self.assertEqual(bl["blocks_approval"], cli_bl["blocks_approval"])
                self.assertEqual(bl["summary"], cli_bl["summary"])
                self.assertEqual(bl["env"]["digest"], cli_bl["env"]["digest"])
                self.assertEqual(bl["updated_at"], cli_bl["updated_at"])

                # Idempotent second call when nothing needs running
                bl2 = satisfy_baseline("fast-t", cwd=repo, state_dir=sdir)
                self.assertEqual(bl2["status"], "passed")
                self.assertEqual(bl2["steps_to_run"], [])
                self.assertEqual(os.getcwd(), saved_cwd)
                self.assertEqual(os.environ, expected_env)

                # Error path still restores cwd and env strictly
                with self.assertRaises(AssertionError):
                    complete_clarify("fast-t", result="Should fail", cwd=repo, state_dir=sdir)
                self.assertEqual(os.getcwd(), saved_cwd)
                self.assertEqual(os.environ, expected_env)
            finally:
                os.chdir(saved_cwd)
                os.environ.clear()
                os.environ.update(saved_env)

    def test_custom_binary_uses_subprocess_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            log_file = tmp / "invocations.log"
            wrapper = tmp / "wrapped-runweld"
            wrapper.write_text(
                f"#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> {json.dumps(str(log_file))}\n"
                f"exec {json.dumps(str(BIN_RUNWELD))} \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

            onboard_repo(repo, binary=wrapper, state_dir=sdir)
            run_cli(["task", "start", "wrap-t", "--goal", "Wrapper check"], cwd=repo, binary=wrapper, state_dir=sdir, check=True)
            complete_clarify("wrap-t", result="Confirmed", cwd=repo, binary=wrapper, state_dir=sdir)
            run_cli(
                ["prototype", "skip", "wrap-t", "--by", "Fixture", "--words", "skip"],
                cwd=repo,
                binary=wrapper,
                state_dir=sdir,
                check=True,
            )
            _write_plan_and_compile(repo, "wrap-t", sdir, phase_checks={"1": ["scripts/check"]})
            bl = satisfy_baseline("wrap-t", cwd=repo, binary=wrapper, state_dir=sdir)
            self.assertEqual(bl["status"], "passed")

            invoked = log_file.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(line.startswith("factory init ") for line in invoked), invoked)
            self.assertTrue(any(line.startswith("profile add fixture ") for line in invoked), invoked)
            self.assertTrue(any(line.startswith("project onboard ") for line in invoked), invoked)
            self.assertTrue(any(line.startswith("clarify start wrap-t") for line in invoked), invoked)
            self.assertTrue(any(line.startswith("clarify done wrap-t") for line in invoked), invoked)
            self.assertTrue(any(line.startswith("plan baseline status wrap-t") for line in invoked), invoked)
            self.assertTrue(any(line.startswith("plan baseline record wrap-t") for line in invoked), invoked)


if __name__ == "__main__":
    unittest.main()
