"""Phase 1: Baseline domain model, environment probing, secret redaction, and Iron Gate #1 workflow gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from runweld.core.baseline import (
    BASELINE_STATUSES,
    FAULT_CATEGORIES,
    STEP_STATUSES,
    inspect_phase_check_command,
)
from runweld.core.structured import (
    StructuredValidationError,
    format_output_schema,
    validate_baseline_verifier,
)
from runweld.errors import RunweldError
from runweld.factory.config import redact_secret_text, write_local_secrets
from runweld.prompts import render_prompt
from runweld.state.notifications import NOTIFICATION_RESOLUTION_ACTIONS
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.workflow.baseline import write_baseline_log
from runweld.workflow.spec_plan import plan_readiness
from cli_helpers import complete_clarify, git_run, make_repo, onboard_repo, run_cli, write_run_contract


class TestRunweldBaselineWorkflow(unittest.TestCase):
    def test_baseline_domain_model_schema_and_prompt(self) -> None:
        # ---------------------------------------------------------------------------
        # 1. Pure domain model, structured schema, prompt template, and notifications
        # ---------------------------------------------------------------------------
        assert "passed_with_accepted_failures" in BASELINE_STATUSES
        assert "not_applicable" in STEP_STATUSES
        assert "config_error" in FAULT_CATEGORIES
        assert {"plan.baseline.run", "plan.baseline.record", "plan.baseline.accept"} <= NOTIFICATION_RESOLUTION_ACTIONS

        schema_md = format_output_schema("baseline_verifier", expected_steps=["requirement:db", "verification:1"])
        assert "requirement:db" in schema_md and "fault_category" in schema_md

        valid_bv = validate_baseline_verifier(
            {
                "summary": "Requirements and verification readiness checked.",
                "steps": [
                    {"id": "requirement:db", "status": "passed", "fault_category": None, "detail": "DB reachable", "log": None},
                    {
                        "id": "verification:1",
                        "status": "failed",
                        "fault_category": "environment_error",
                        "detail": "Missing local fixture service",
                        "log": "connect refused",
                    },
                ],
            },
            expected_steps=["requirement:db", "verification:1"],
            secrets=("TOP_SECRET_TOKEN_999",),
        )
        assert len(valid_bv["steps"]) == 2
        assert valid_bv["steps"][1]["fault_category"] == "environment_error"

        # Reject secret leak in baseline_verifier output
        try:
            validate_baseline_verifier(
                {
                    "summary": "Checked",
                    "steps": [
                        {
                            "id": "requirement:db",
                            "status": "passed",
                            "fault_category": None,
                            "detail": "Connected using TOP_SECRET_TOKEN_999",
                            "log": None,
                        }
                    ],
                },
                expected_steps=["requirement:db"],
                secrets=("TOP_SECRET_TOKEN_999",),
            )
            raise AssertionError("expected secret leak rejection")
        except StructuredValidationError as exc:
            assert any("secret" in e.lower() for e in exc.errors), exc.errors

        # Reject missing fault_category on failed step
        try:
            validate_baseline_verifier(
                {
                    "summary": "Checked",
                    "steps": [{"id": "requirement:db", "status": "failed", "fault_category": None, "detail": "Broken"}],
                },
                expected_steps=["requirement:db"],
            )
            raise AssertionError("expected missing fault_category rejection")
        except StructuredValidationError as exc:
            assert any("fault_category" in e for e in exc.errors), exc.errors

        # Render baseline-verifier prompt and verify RUNTIME.md is attached
        rendered_prompt = render_prompt(
            "baseline-verifier",
            task_id="demo-task",
            executor="codex / gpt-5.4",
            worktree="/tmp/wt",
            base_sha="deadbeef1234",
            task_dir="/tmp/task",
            knowledge_block="",
            output_instructions=schema_md,
            runtime_block="- No extra runtime",
            steps_block="- requirement:db",
        )
        assert "Baseline Preflight Verifier Brief" in rendered_prompt
        assert "deadbeef1234" in rendered_prompt
        assert "runtime" in rendered_prompt.lower()

    def test_baseline_cli_workflow_probing_redaction_and_gate(self) -> None:
        # ---------------------------------------------------------------------------
        # 2. End-to-end CLI workflow, probing, redaction, selective invalidation, Gate #1
        # ---------------------------------------------------------------------------
        with tempfile.TemporaryDirectory(prefix="runweld-baseline-p1-") as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            bin_dir = root / "fake-bin"
            bin_dir.mkdir()

            # Create a fake tool on PATH so we can test tool-version invalidation deterministically
            fake_tool = bin_dir / "fakeprobe"
            fake_tool.write_text("#!/bin/sh\necho 'fakeprobe 1.0.0'\n", encoding="utf-8")
            fake_tool.chmod(0o755)

            repo = make_repo(root, "repo")
            (repo / "scripts" / "test").write_text('#!/bin/sh\ntest -f "$1"\n', encoding="utf-8")
            (repo / "scripts" / "test").chmod(0o755)
            (repo / "src" / "existing.py").write_text("VALUE = 1\n", encoding="utf-8")
            (repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
            git_run(["add", "."], cwd=repo)
            git_run(["commit", "-m", "add scripts and src"], cwd=repo)

            # Phase check classification unit checks against real repo tree
            existing_info = inspect_phase_check_command(repo, "scripts/test src/existing.py", territory=["src/existing.py"])
            assert existing_info["applicable"] is True and not existing_info["missing_targets"], existing_info

            planned_new_info = inspect_phase_check_command(repo, "scripts/test src/planned_new.py", territory=["src/planned_new.py"])
            assert planned_new_info["applicable"] is False
            assert planned_new_info["missing_targets"] == ["src/planned_new.py"], planned_new_info
            assert "do not exist on base yet" in (planned_new_info["not_applicable_reason"] or "")

            missing_runner_info = inspect_phase_check_command(repo, "scripts/missing_runner src/planned_new.py", territory=["src/planned_new.py"])
            assert missing_runner_info["applicable"] is True
            assert missing_runner_info["missing_runner"] == "scripts/missing_runner", missing_runner_info

            bad_syntax_info = inspect_phase_check_command(repo, 'bash -c "unterminated', territory=["src/"])
            assert bad_syntax_info["applicable"] is True and bad_syntax_info["invalid_syntax"] is True

            # Initialize factory, profile, and onboard project
            onboard_repo(repo, factory_name="personal", slug="demo", state_dir=state_dir)
            run_cli(["task", "start", "demo-bl", "--goal", "Verify baseline gate", "--project", "personal/demo"], cwd=repo, state_dir=state_dir, check=True)

            # Configure machine-local secret for this project
            with mock.patch.dict(os.environ, {"RUNWELD_STATE_DIR": str(state_dir)}):
                task_ref = resolve_task_ref(factory_name="personal", project_slug="demo", task_id="demo-bl")
                secret_val = "SUPER_SECRET_API_KEY_XYZ123"
                account_pw = "admin-pass-98765"
                write_local_secrets(
                    task_ref.project,
                    env={"API_SECRET": secret_val},
                    accounts={"admin": f"admin@example.com / {account_pw}"},
                )
                assert redact_secret_text(task_ref.project, f"key={secret_val} pw={account_pw}") == "key=[redacted] pw=[redacted]"

                # Symlink log protection
                logs_dir = task_ref.task_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                escape_target = root / "outside.log"
                escape_target.write_text("original", encoding="utf-8")
                symlink_log = logs_dir / "baseline-evil.log"
                symlink_log.symlink_to(escape_target)
                try:
                    write_baseline_log(task_ref, "evil", "should fail")
                    raise AssertionError("expected symlink log rejection")
                except RunweldError as exc:
                    assert exc.code == "bad-baseline-log"
                symlink_log.unlink()

                # Complete clarify & skip prototype to enter `plan`
                complete_clarify("demo-bl", result="Clarified", cwd=repo, state_dir=state_dir)
                run_cli(
                    ["prototype", "skip", "demo-bl", "--by", "Owner", "--words", "No prototype needed"],
                    cwd=repo, state_dir=state_dir, check=True,
                )

                # Write plan.md, summary.md, and run.toml with applicable + planned-new-target phase checks + requirement + verification
                tdir = task_ref.task_dir
                (tdir / "plan.md").write_text(
                    "# Baseline Gate Demo\n\n"
                    "## Phases\n\n"
                    "### Phase 1: Add new module\n"
                    "Territory: src/existing.py, src/planned_new.py\n"
                    "Waits: none\n\n"
                    "Add `src/planned_new.py` and keep `src/existing.py` passing.\n\n"
                    "## Done\n\n"
                    "1. CLI runs cleanly against the new module.\n",
                    encoding="utf-8",
                )
                (tdir / "summary.md").write_text("Add `src/planned_new.py` and verify baseline gating.\n", encoding="utf-8")

                # Configure run.toml with full/required checks (including fakeprobe), phase checks, requirement, and verification
                run_toml = (tdir / "run.toml").read_text(encoding="utf-8")
                run_toml = run_toml.replace('full = ["scripts/check", "scripts/test"]', 'full = ["scripts/check", "fakeprobe --version"]')
                run_toml = run_toml.replace('full = ["scripts/check"]', 'full = ["scripts/check", "fakeprobe --version"]')
                if 'fakeprobe --version' not in run_toml:
                    run_toml = run_toml.replace("full = []", 'full = ["scripts/check", "fakeprobe --version"]')
                run_toml = run_toml.replace("required = []", 'required = ["scripts/check"]')
                if "[requirements]\n" in run_toml:
                    run_toml = run_toml.replace("[requirements]\n", '[requirements]\nlocal_env = "Local Python 3 runtime is available"\n', 1)
                else:
                    run_toml += '\n[requirements]\nlocal_env = "Local Python 3 runtime is available"\n'
                (tdir / "run.toml").write_text(run_toml, encoding="utf-8")
                write_run_contract(
                    tdir,
                    phase_checks={"1": ["scripts/test src/existing.py", "scripts/test src/planned_new.py"]},
                    rationales={"1": "Scoped to Phase 1 files src/existing.py and src/planned_new.py"},
                    verification={
                        "1": {
                            "setup": "Clean worktree on base",
                            "action": "Run demo check command",
                            "interactions": ["Verify exit code is zero"],
                            "expected": "Command outputs ok",
                            "cleanup": "Remove temporary files",
                            "needs": ["local_env"],
                            "mocks": [],
                        }
                    },
                )

                env_v1 = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
                run_cli(["plan", "compile", "demo-bl"], cwd=repo, state_dir=state_dir, env=env_v1, check=True)

                # plan review must omit approve_command while baseline is pending
                rev_proc = run_cli(["plan", "review", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True)
                rev_data = json.loads(rev_proc.stdout)
                revision = rev_data["revision"]
                assert "approve_command" not in rev_data, rev_data
                assert rev_data["baseline"]["status"] == "pending"
                assert rev_data["baseline"]["blocks_approval"] is True

                # plan approve must refuse with baseline-required
                ap_fail = run_cli(
                    ["plan", "approve", "demo-bl", "--revision", revision, "--by", "Owner", "--words", "Approve now", "--json"],
                    cwd=repo, state_dir=state_dir, env=env_v1, check=False,
                )
                assert ap_fail.returncode != 0
                assert "baseline-required" in ap_fail.stderr, ap_fail.stderr

                # Zero-subprocess UI polling check: plan_readiness(..., direct=True) must NOT spawn subprocesses
                st_now = load_state(task_ref)
                with mock.patch("subprocess.run", side_effect=AssertionError("UI polling must not spawn subprocesses")):
                    rd_direct = plan_readiness(tdir, st_now, direct=True)
                assert rd_direct["ready_for_approval"] is False
                assert rd_direct["revision"] is None
                assert rd_direct["baseline"]["blocks_approval"] is True
                assert rd_direct["baseline"]["env"]["probed_tools"] is False
                assert "requirements.txt" in rd_direct["baseline"]["env"]["lockfiles"]

                # Check step list from plan baseline status
                st_proc = run_cli(["plan", "baseline", "status", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True)
                bl_status = json.loads(st_proc.stdout)["baseline"]
                steps_by_kind: dict[str, list[dict]] = {}
                for s in bl_status["steps"]:
                    steps_by_kind.setdefault(s["kind"], []).append(s)

                # Deduplicated union of full + required should have 2 check steps (scripts/check once + fakeprobe --version)
                assert len(steps_by_kind["check"]) == 2, steps_by_kind["check"]
                assert len(steps_by_kind["phase_check"]) == 2, steps_by_kind["phase_check"]
                na_steps = [s for s in steps_by_kind["phase_check"] if not s["applicable"]]
                app_steps = [s for s in steps_by_kind["phase_check"] if s["applicable"]]
                assert len(na_steps) == 1 and na_steps[0]["missing_targets"] == ["src/planned_new.py"]
                assert len(app_steps) == 1
                assert len(steps_by_kind["requirement"]) == 1
                assert len(steps_by_kind["verification"]) == 1
                assert bl_status["env"]["tools"].get("fakeprobe") == "fakeprobe 1.0.0"

                # Dirty worktree must block baseline record
                wt = Path(st_now["worktree"])
                (wt / "src" / "existing.py").write_text("VALUE = 2\n", encoding="utf-8")
                dirty_rec = run_cli(
                    ["plan", "baseline", "record", "demo-bl", "--step", steps_by_kind["check"][0]["id"], "--status", "passed", "--json"],
                    cwd=repo, state_dir=state_dir, env=env_v1, check=False,
                )
                assert dirty_rec.returncode != 0
                assert "baseline-dirty-base" in dirty_rec.stderr, dirty_rec.stderr
                (wt / "src" / "existing.py").write_text("VALUE = 1\n", encoding="utf-8")

                # Record all steps: one check fails with secret in detail & log-text, planned-new phase check is not_applicable, others pass
                failing_step_id = steps_by_kind["check"][0]["id"]
                for s in bl_status["steps"]:
                    sid = s["id"]
                    if sid == failing_step_id:
                        rec_p = run_cli(
                            [
                                "plan", "baseline", "record", "demo-bl",
                                "--step", sid, "--status", "failed", "--fault", "base_failure", "--exit-code", "1",
                                "--detail", f"Failed with {secret_val}",
                                "--log-text", f"stdout leak: {secret_val} and {account_pw}\n",
                                "--json",
                            ],
                            cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                        )
                        rec_json = rec_p.stdout
                        assert secret_val not in rec_json and account_pw not in rec_json
                        rec_step = next(st for st in json.loads(rec_json)["baseline"]["steps"] if st["id"] == sid)
                        log_path = Path(rec_step["log_path"])
                        log_body = log_path.read_text(encoding="utf-8")
                        assert secret_val not in log_body and account_pw not in log_body
                        assert "[redacted]" in log_body
                    elif not s["applicable"]:
                        run_cli(
                            ["plan", "baseline", "record", "demo-bl", "--step", sid, "--status", "not_applicable", "--json"],
                            cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                        )
                    else:
                        run_cli(
                            ["plan", "baseline", "record", "demo-bl", "--step", sid, "--status", "passed", "--json"],
                            cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                        )

                # Still blocked while failing step is unaccepted
                rev_failed = json.loads(run_cli(["plan", "review", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True).stdout)
                assert rev_failed["baseline"]["status"] == "failed"
                assert "approve_command" not in rev_failed

                # Accept the failing step as a known failure
                acc_proc = run_cli(
                    [
                        "plan", "baseline", "accept", "demo-bl",
                        "--step", failing_step_id,
                        "--reason", f"Pre-existing flake (ignoring {secret_val})",
                        "--by", "Owner",
                        "--words", "Accept known base failure",
                        "--json",
                    ],
                    cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                )
                assert secret_val not in acc_proc.stdout
                acc_bl = json.loads(acc_proc.stdout)["baseline"]
                assert acc_bl["status"] == "passed_with_accepted_failures"
                assert acc_bl["blocks_approval"] is False
                # Step status MUST remain "failed" (never mutated to "passed")
                failed_step_rec = next(s for s in acc_bl["steps"] if s["id"] == failing_step_id)
                assert failed_step_rec["status"] == "failed" and failed_step_rec["accepted"] is True
                assert len(acc_bl["accepted_failures"]) == 1

                # Now plan review includes approve_command!
                rev_ready = json.loads(run_cli(["plan", "review", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True).stdout)
                assert "approve_command" in rev_ready
                assert rev_ready["baseline"]["status"] == "passed_with_accepted_failures"

                # Selective invalidation: edit ONLY the requirement in run.toml -> only requirement step invalidates!
                edited_run = (tdir / "run.toml").read_text(encoding="utf-8").replace(
                    'local_env = "Local Python 3 runtime is available"',
                    'local_env = "Local Python 3.11+ runtime is available"',
                )
                (tdir / "run.toml").write_text(edited_run, encoding="utf-8")
                stale_after_req = json.loads(run_cli(["plan", "baseline", "status", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True).stdout)["baseline"]
                assert stale_after_req["status"] == "stale"
                assert stale_after_req["blocks_approval"] is True
                assert stale_after_req["steps_to_run"] == ["requirement:local-env"], stale_after_req["steps_to_run"]
                assert failing_step_id in stale_after_req["reusable_steps"]

                # Re-record ONLY the affected requirement step -> unlocks approval again!
                run_cli(
                    ["plan", "baseline", "record", "demo-bl", "--step", "requirement:local-env", "--status", "passed", "--json"],
                    cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                )
                after_refresh = json.loads(run_cli(["plan", "baseline", "status", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True).stdout)["baseline"]
                assert after_refresh["status"] == "passed_with_accepted_failures"
                assert after_refresh["blocks_approval"] is False

                # Tool version change invalidates baseline AND stale acceptance!
                fake_tool.write_text("#!/bin/sh\necho 'fakeprobe 2.0.0'\n", encoding="utf-8")
                stale_after_tool = json.loads(run_cli(["plan", "baseline", "status", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True).stdout)["baseline"]
                assert stale_after_tool["status"] == "stale"
                assert stale_after_tool["blocks_approval"] is True
                assert stale_after_tool["accepted_failures"] == []
                assert len(stale_after_tool["stale_accepted_failures"]) == 1
                assert stale_after_tool["env"]["tools"].get("fakeprobe") == "fakeprobe 2.0.0"

                # Re-record all steps cleanly on fakeprobe 2.0.0 and approve!
                for s in stale_after_tool["steps"]:
                    st_val = "not_applicable" if not s["applicable"] else "passed"
                    run_cli(
                        ["plan", "baseline", "record", "demo-bl", "--step", s["id"], "--status", st_val, "--json"],
                        cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                    )

                rev_final = json.loads(run_cli(["plan", "review", "demo-bl", "--json"], cwd=repo, state_dir=state_dir, env=env_v1, check=True).stdout)
                assert rev_final["baseline"]["status"] == "passed"
                assert "approve_command" in rev_final

                ap_ok = run_cli(
                    [
                        "plan", "approve", "demo-bl",
                        "--revision", rev_final["revision"],
                        "--by", "Owner",
                        "--words", "Approved after baseline",
                        "--json",
                    ],
                    cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                )
                ap_data = json.loads(ap_ok.stdout)
                assert ap_data["stage"] == "build"

                # Verify immutable revision snapshot metadata records baseline audit info
                meta_path = Path(ap_data["snapshot_dir"]) / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                assert meta["baseline"]["status"] == "passed"
                assert meta["baseline"]["base_sha"] == st_now["base"]
                assert meta["baseline"]["env"]["tools"]["fakeprobe"] == "fakeprobe 2.0.0"

                # Verify strict isolation from Review/Verify
                st_after_approve = load_state(task_ref)
                assert st_after_approve["review"]["cycles"] == []

                # D5: Shell redirections must not be misclassified as missing repo targets
                for redir_cmd in (
                    "scripts/check src/existing.py > out.log",
                    "scripts/check src/existing.py >> out.log",
                    "scripts/check src/existing.py 2> err.log",
                    "scripts/check src/existing.py 2>&1",
                    "scripts/check < in.txt src/existing.py",
                ):
                    insp = inspect_phase_check_command(repo, redir_cmd, ["src/existing.py"])
                    assert insp["applicable"] is True, (redir_cmd, insp)
                    assert insp["missing_targets"] == [], (redir_cmd, insp)

                # D6: Recording a previously accepted step as passed clears obsolete accepted_failures
                assert rev_final["baseline"]["accepted_failures"] == [], rev_final["baseline"]
                assert rev_final["baseline"]["stale_accepted_failures"] == [], rev_final["baseline"]

                # D3 & D10: --keep-running preserves active "running" aggregate status; manual record clears stale "running"
                with mutate_state(task_ref) as mst:
                    mst["plan"]["baseline"]["status"] = "running"
                mid_rec = json.loads(
                    run_cli(
                        [
                            "plan", "baseline", "record", "demo-bl",
                            "--step", failing_step_id, "--status", "passed", "--keep-running", "--json",
                        ],
                        cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                    ).stdout
                )
                assert mid_rec["baseline"]["status"] == "running", mid_rec["baseline"]
                settled_rec = json.loads(
                    run_cli(
                        [
                            "plan", "baseline", "record", "demo-bl",
                            "--step", failing_step_id, "--status", "passed", "--json",
                        ],
                        cwd=repo, state_dir=state_dir, env=env_v1, check=True,
                    ).stdout
                )
                assert settled_rec["baseline"]["status"] == "passed", settled_rec["baseline"]

                # D8: write_baseline_log must fail closed when <task>/logs itself is a symlink
                outside_dir = root / "outside-logs"
                outside_dir.mkdir()
                sym_logs_task = root / "sym-task"
                sym_logs_task.mkdir()
                (sym_logs_task / "logs").symlink_to(outside_dir)
                sym_ref = mock.Mock(task_dir=sym_logs_task, project=task_ref.project)
                try:
                    write_baseline_log(sym_ref, "escape", "should not write")
                    raise AssertionError("expected bad-baseline-log for symlinked logs dir")
                except RunweldError as exc:
                    assert exc.code == "bad-baseline-log", exc
                assert not list(outside_dir.iterdir()), "symlinked logs dir must not be written through"


if __name__ == "__main__":
    unittest.main()
