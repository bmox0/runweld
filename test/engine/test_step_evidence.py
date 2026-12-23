from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest

from runweld.core.structured import validate_verifier
from runweld.core.verification import normalize_steps, verification_problems
from runweld.errors import RunweldError
from runweld.factory.config import write_local_secrets
from runweld.state.store import (
    format_task_run_toml,
    load_state,
    mutate_state,
    read_task_run_toml,
    resolve_task_ref,
)
from runweld.workflow.review import current_verify_results, verify_brief_lines
from cli_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli, verification_steps

REPO_ROOT = Path(__file__).resolve().parents[2]


class StepEvidenceTests(unittest.TestCase):
    def test_step_evidence_and_browser_scenario(self):
        driver = REPO_ROOT / "resources" / "workflow" / "browser-test" / "tab.mjs"

        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            task = json.loads(run_cli(
                ["task", "start", "steps", "--goal", "Verify search", "--json"],
                cwd=repo, state_dir=state_dir, check=True,
            ).stdout)
            tree = Path(task["worktree"])
            ref = resolve_task_ref(cwd=tree)
            artifacts = ref.task_dir / "artifacts"
            head = git_run(["rev-parse", "HEAD"], cwd=tree)

            def cli(*args, check=False):
                return run_cli(list(args), cwd=tree, state_dir=state_dir, check=check)

            with mutate_state(ref) as st:
                st["stage"] = "review"
                st["plan"]["done_cases"] = [{"n": 1, "text": "Search finds widgets", "manual": False}]
                st["run"]["checks"] = {}
                st["run"]["runtime"]["e2e"] = "Start the isolated search server"
                st["run"]["requirements"] = {"database": "Load widget fixtures"}
                st["review"]["cycles"] = [{
                    "id": 1, "head": head, "results": [], "checks": [], "findings": [], "fixes": [],
                    "reviews": [{"assignment": "cycle-1-initial", "range": f"{head}..{head}", "head": head}],
                }]

            args = ["review", "verify", "result", "--case", "1", "--cycle", "1", "--head", head, "--json"]
            (artifacts / "launch.log").write_text("Application started\n")
            empty_steps = cli(*args, "--steps-json", json.dumps([]))
            assert empty_steps.returncode != 0 and "bad-steps" in empty_steps.stderr, (
                "[build#step-evidence] empty step list must not pass the case", empty_steps.stderr, empty_steps.stdout
            )
            blank_step = cli(*args, "--steps-json", json.dumps([
                {"step": "   ", "outcome": "passed", "capture": "launch.log"},
            ]))
            assert blank_step.returncode != 0 and "bad-steps" in blank_step.stderr, blank_step.stderr
            multiline_step = cli(*args, "--steps-json", json.dumps([
                {"step": "step\nname", "outcome": "passed", "capture": "launch.log"},
            ]))
            assert multiline_step.returncode != 0 and "bad-steps" in multiline_step.stderr, multiline_step.stderr
            st = load_state(ref)
            cases = st["plan"]["done_cases"]
            cfg = st["run"]
            assert "verification" not in cfg, cfg
            assert verification_problems(cfg, cases) == []

            brief = json.loads(cli("review", "verify", "brief", "--json", check=True).stdout)
            instructions = Path(brief["brief"]).read_text()
            for text in ("Load widget fixtures", "Start the isolated search server", "Search finds widgets"):
                assert text in instructions, instructions

            order = ["setup", "action", "interaction-1", "interaction-2", "expected", "cleanup"]

            def captured_steps(label):
                result = []
                for step in order:
                    filename = f"{label}-{step}.log"
                    (artifacts / filename).write_text(f"Observed {step}: 0 failed\n")
                    result.append({"step": step, "outcome": "passed", "capture": filename})
                return result

            def record(steps, *more, check=False):
                return cli(*args, "--steps-json", json.dumps(steps), *more, check=check)

            steps = captured_steps("first")
            assert "verify-target-mismatch" in record(steps, "--head", "0" * len(head)).stderr
            assert "bad-steps" in record([]).stderr
            assert "bad-steps" in record([*steps, steps[-1]]).stderr
            reused = deepcopy(steps)
            reused[1]["capture"] = reused[0]["capture"]
            assert "bad-capture" in record(reused).stderr
            first_capture = artifacts / steps[0]["capture"]
            second_capture = artifacts / steps[1]["capture"]
            originally_second = second_capture.read_bytes()
            second_capture.write_bytes(first_capture.read_bytes())
            assert "identical captures" in record(steps).stderr
            second_capture.write_bytes(originally_second)

            (artifacts / "outside.log").symlink_to(tree / "README.md")
            symlink = deepcopy(steps)
            symlink[1]["capture"] = "outside.log"
            assert "bad-capture" in record(symlink).stderr
            symlink[1]["capture"] = str(tree / "README.md")
            assert "bad-capture" in record(symlink).stderr
            write_local_secrets(ref.project, env={"TEST_PASSWORD": "fixture-secret"})
            (artifacts / steps[0]["capture"]).write_text("fixture-secret\n")
            secret = record(steps)
            assert "secret-evidence" in secret.stderr and "fixture-secret" not in secret.stderr
            (artifacts / steps[0]["capture"]).write_text("seeded A\n")

            # An invalid UTF-8 byte cannot hide a later failure marker in a log. [build#step-evidence]
            (artifacts / steps[1]["capture"]).write_bytes(b"\xff\nFAILED expected 14, saw 18\n")
            # A textual failure remains a failure even when the runner writes an .out file. [build#step-evidence]
            steps[2]["capture"] = "first-interaction-1.out"
            (artifacts / steps[2]["capture"]).write_text("ok           1. feed — FAILED expected 14, saw 18\n")
            steps[3] = {"step": "interaction-2", "outcome": "not-reached", "detail": "No simulator available"}
            from_worker = validate_verifier({"results": [{"case": 1, "steps": steps}]}, expected_cases=[1], run_cfg=cfg, artifacts=artifacts)
            assert from_worker["results"][0]["outcome"] == "failed"
            assert "contradicts" in record(steps, "--outcome", "passed").stderr
            first = json.loads(record(from_worker["results"][0]["steps"], check=True).stdout)
            assert first["outcome"] == "failed"
            assert [s["outcome"] for s in first["steps"]] == ["passed", "failed", "failed", "not-reached", "passed", "passed"]
            assert first["retry_of"] is None and first["head"] == head
            assert all(s["sha256"] for s in first["steps"] if s["capture"])
            assert "stale-capture" in record(steps).stderr

            # Reject duplicate IDs even when validating an already supplied list. [planning#complete-run-contract]
            duplicate = {"n": 1, "text": "Empty results explain the mismatch", "manual": False}
            assert "duplicate Done number 1" in verification_problems(cfg, [*cases, duplicate])

            judge = ("judge", "verdict", "pass", "--report", "Works", "--predicted", "pass", "--engine", "fixture", "--retro", "no",
                     "--changes-json", '[{"behavior":"Widget search works","plan_ref":"Done #1"}]')
            assert "verify-incomplete" in cli(*judge, "--evidence-note", "Trust the launch").stderr

            unavailable = captured_steps("unavailable")
            unavailable[2] = {"step": "interaction-1", "outcome": "not-reached", "detail": "No simulator"}
            blocked = json.loads(record(unavailable, check=True).stdout)
            assert blocked["outcome"] == "not-reached" and blocked["retry_of"] == first["id"]
            assert "verify-incomplete" in cli(*judge).stderr

            repaired = captured_steps("retry")
            # Binary captures are opaque even if their payload contains a failure marker. [build#step-evidence]
            repaired[4]["capture"] = "retry-screenshot.png"
            (artifacts / repaired[4]["capture"]).write_bytes(b"\x89PNG\r\n\x1a\n\0\nFAILED\n")
            parsed = validate_verifier({"results": [{"case": 1, "steps": repaired}]}, expected_cases=[1], run_cfg=cfg, artifacts=artifacts)
            (artifacts / repaired[0]["capture"]).write_text("changed since the worker submitted\n")
            assert "stale-capture" in record(parsed["results"][0]["steps"]).stderr
            success = json.loads(record(repaired, check=True).stdout)
            assert success["outcome"] == "passed" and success["retry_of"] == blocked["id"]
            chosen = artifacts / repaired[4]["capture"]
            clean_evidence = chosen.read_bytes()
            chosen.write_text("changed since we recorded the case\n")
            assert "verify-missing" in cli(*judge, "--evidence-note", "Trust the old evidence").stderr
            chosen.write_bytes(clean_evidence)
            cli("judge", "verdict", "evidence-owed", "--owed", "verify", "--case", "1", "--report", "Repeat the result", check=True)
            assert "verify-missing" in cli(*judge).stderr
            checked_again = json.loads(record(captured_steps("asked"), check=True).stdout)
            assert checked_again["retry_of"] == success["id"]
            cli(*judge, check=True)
            assert [item["id"] for item in load_state(ref)["review"]["cycles"][0]["results"]] == [
                first["id"], blocked["id"], success["id"], checked_again["id"],
            ]

            scenario = tmp / "browser-scenario.mjs"
            scenario.write_text("""
export default async ({step}) => {
  await step("returned failure", async () => "FAILED expected 14, saw 18")
  await step("thrown failure", async () => { throw new Error("FAILED pointer blocked") })
  await step("structured failure", async () => ({outcome: "failed", detail: "Mismatch"}))
  await step("independent assertion", async () => "0 failed")
  await step("unavailable", async () => ({status: "not-reached", detail: "No simulator"}))
  await step("dependent assertion", async () => { throw new Error("should not run") })
  await step("cleanup", async () => "removed fixture", {independent: true})
}
""")
            browser = subprocess.run(
                ["node", "--input-type=module", "-e", """
const {runScenario} = await import(process.argv[1])
const page = {on() {}, url: () => "about:blank", async screenshot() {}}
console.log(JSON.stringify(await runScenario(page, process.argv[2], null)))
""", driver.as_uri(), str(scenario)],
                env={**os.environ, "TAB_OUT": str(tmp / "browser")},
                check=True, capture_output=True, text=True,
            )
            result = json.loads(browser.stdout)
            assert result["outcome"] == "failed", result
            assert result["output"].count("FAILED       ") == 3, result
            assert "ok           4. independent assertion" in result["output"], result
            assert "NOT REACHED  6. dependent assertion" in result["output"], result
            assert "ok           7. cleanup" in result["output"], result

    def test_custom_steps_and_mock_disclosure(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            task = json.loads(run_cli(
                ["task", "start", "freeform", "--goal", "Verify with custom steps and mock disclosure", "--json"],
                cwd=repo, state_dir=state_dir, check=True,
            ).stdout)
            tree = Path(task["worktree"])
            ref = resolve_task_ref(cwd=tree)
            artifacts = ref.task_dir / "artifacts"
            head = git_run(["rev-parse", "HEAD"], cwd=tree)

            with mutate_state(ref) as st:
                st["stage"] = "review"
                st["plan"]["done_cases"] = [{"n": 1, "text": "CLI prints greeting", "manual": False}]
                st["run"]["checks"] = {}
                st["run"]["runtime"]["e2e"] = "Run python3 -m app --greet"
                st["run"]["requirements"] = {"api": "Start local API on $RUNWELD_PORT"}
                st["review"]["cycles"] = [{
                    "id": 1, "head": head, "results": [], "checks": [], "findings": [], "fixes": [],
                    "reviews": [{"assignment": "cycle-1-initial", "range": f"{head}..{head}", "head": head}],
                }]

            st = load_state(ref)
            assert "verification" not in st["run"], st["run"]
            assert verification_problems(st["run"], st["plan"]["done_cases"]) == []

            brief = json.loads(run_cli(
                ["review", "verify", "brief", "--json"], cwd=tree, state_dir=state_dir, check=True,
            ).stdout)
            instructions = Path(brief["brief"]).read_text()
            assert "Run python3 -m app --greet" in instructions, instructions
            assert "Start local API on $RUNWELD_PORT" in instructions, instructions
            assert "Case 1: CLI prints greeting" in instructions, instructions

            (artifacts / "boot.log").write_text("booted api\n")
            (artifacts / "check-greeting.log").write_text("hi\n")
            (artifacts / "teardown.log").write_text("stopped api\n")
            custom_steps = [
                {"step": "boot-api", "outcome": "passed", "capture": "boot.log"},
                {"step": "check-greeting", "outcome": "passed", "capture": "check-greeting.log", "mock": "fake-api"},
                {"step": "teardown", "outcome": "passed", "capture": "teardown.log"},
            ]

            # Blank and multiline mock disclosures are rejected.
            for bad_mock_val in ("", "   ", "fake\napi"):
                bad_mocked = deepcopy(custom_steps)
                bad_mocked[1]["mock"] = bad_mock_val
                bad_mock = run_cli(
                    ["review", "verify", "result", "--case", "1", "--cycle", "1", "--head", head,
                     "--steps-json", json.dumps(bad_mocked), "--json"],
                    cwd=tree, state_dir=state_dir,
                )
                assert bad_mock.returncode != 0 and "bad-steps" in bad_mock.stderr, (bad_mock_val, bad_mock.stderr)

            # Machine-local secrets in mock disclosure are rejected without leaking.
            write_local_secrets(ref.project, env={"MOCK_TOKEN": "mock-secret-xyz"})
            secret_mocked = deepcopy(custom_steps)
            secret_mocked[1]["mock"] = "stubbed with mock-secret-xyz"
            secret_mock = run_cli(
                ["review", "verify", "result", "--case", "1", "--cycle", "1", "--head", head,
                 "--steps-json", json.dumps(secret_mocked), "--json"],
                cwd=tree, state_dir=state_dir,
            )
            assert secret_mock.returncode != 0 and "secret-evidence" in secret_mock.stderr, secret_mock.stderr
            assert "mock-secret-xyz" not in secret_mock.stderr

            rec = json.loads(run_cli(
                ["review", "verify", "result", "--case", "1", "--cycle", "1", "--head", head,
                 "--steps-json", json.dumps(custom_steps), "--json"],
                cwd=tree, state_dir=state_dir, check=True,
            ).stdout)
            assert rec["outcome"] == "passed"
            assert [s["step"] for s in rec["steps"]] == ["boot-api", "check-greeting", "teardown"]
            assert rec["steps"][1]["mock"] == "fake-api"
            assert rec["capture"] == str(artifacts / "teardown.log")

            st_after = load_state(ref)
            valid = current_verify_results(st_after, st_after["review"]["cycles"][0], head, artifacts)
            assert 1 in valid and valid[1]["id"] == rec["id"]

            helper_steps = verification_steps(ref.task_dir, 1, run=st_after["run"])
            assert [s["step"] for s in helper_steps] == ["setup", "verify", "cleanup"]

    def test_verification_section_rejected_and_normalize_steps_mocks(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            task = json.loads(run_cli(
                ["task", "start", "nomocks", "--goal", "Verify checkout", "--json"],
                cwd=repo, state_dir=state_dir, check=True,
            ).stdout)
            tree = Path(task["worktree"])
            ref = resolve_task_ref(cwd=tree)
            artifacts = ref.task_dir / "artifacts"

            run_cfg, _ = read_task_run_toml(ref.task_dir)
            assert "verification" not in run_cfg, run_cfg
            run_cfg["requirements"] = {"database": "Seed checkout fixtures"}
            formatted = format_task_run_toml(run_cfg)
            assert "verification" not in tomllib.loads(formatted)
            (ref.task_dir / "run.toml").write_text(formatted, encoding="utf-8")
            reloaded, _ = read_task_run_toml(ref.task_dir)
            assert "verification" not in reloaded
            assert reloaded == run_cfg

            cases = [{"n": 1, "text": "Checkout succeeds", "manual": False}]
            assert verification_problems(reloaded, cases) == []

            # Unknown sections in run.toml (including [verification]) are rejected by read_task_run_toml.
            for bad_toml, expected_name in (
                (formatted + '\n[verification]\n', "verification"),
                (formatted + '\n[verification."1"]\nhint = "Exercise checkout"\n', "verification"),
                (formatted + '\n[unknown_section]\nflag = true\n', "unknown_section"),
            ):
                (ref.task_dir / "run.toml").write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(RunweldError) as ctx_read:
                    read_task_run_toml(ref.task_dir)
                assert ctx_read.exception.code == "bad-run-config", ctx_read.exception
                assert expected_name in ctx_read.exception.message.lower(), ctx_read.exception.message
            (ref.task_dir / "run.toml").write_text(formatted, encoding="utf-8")

            st = load_state(ref)
            st["plan"]["done_cases"] = cases
            st["run"] = reloaded
            _ctx, case_lines = verify_brief_lines(st, cases)
            rendered = "\n".join(case_lines)
            assert "Checkout succeeds" in rendered

            (artifacts / "checkout.log").write_text("checkout succeeded\n")
            normalized = normalize_steps(
                [{"step": "run-checkout", "outcome": "passed", "capture": "checkout.log", "mock": "payment-gateway"}],
                artifacts,
            )
            assert normalized[0]["mock"] == "payment-gateway"

            normalized_none = normalize_steps(
                [{"step": "run-checkout", "outcome": "passed", "capture": "checkout.log", "mock": None}],
                artifacts,
            )
            assert normalized_none[0]["mock"] is None

            for bad_mock_val in ("", "   ", "payment\ngateway", "payment\rgateway"):
                with self.assertRaises(RunweldError) as ctx_err:
                    normalize_steps(
                        [{"step": "run-checkout", "outcome": "passed", "capture": "checkout.log", "mock": bad_mock_val}],
                        artifacts,
                    )
                assert ctx_err.exception.code == "bad-steps", (bad_mock_val, ctx_err.exception)

            with self.assertRaises(RunweldError) as ctx_sec:
                normalize_steps(
                    [{"step": "run-checkout", "outcome": "passed", "capture": "checkout.log", "mock": "uses top-secret-val"}],
                    artifacts,
                    secrets=("top-secret-val",),
                )
            assert ctx_sec.exception.code == "secret-evidence", ctx_sec.exception

            helper_steps = verification_steps(ref.task_dir, 1)
            assert [s["step"] for s in helper_steps] == ["setup", "verify", "cleanup"]


if __name__ == "__main__":
    unittest.main()
