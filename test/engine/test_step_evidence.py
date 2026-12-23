from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from runweld.core.structured import validate_verifier
from runweld.core.verification import verification_problems
from runweld.factory.config import write_local_secrets
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from cli_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli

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
                st["run"]["verification"] = {"1": {
                    "setup": "Insert a widget named A",
                    "action": "Open search",
                    "interactions": ["Enter A", "Submit search"],
                    "expected": "Widget A appears",
                    "cleanup": "Remove the seeded widget",
                    "needs": ["database"],
                    "mocks": [],
                }}
                st["run"]["requirements"] = {"database": "Load widget fixtures"}
                st["review"]["cycles"] = [{
                    "id": 1, "head": head, "results": [], "checks": [], "findings": [], "fixes": [],
                    "reviews": [{"assignment": "cycle-1-initial", "range": f"{head}..{head}", "head": head}],
                }]

            args = ["review", "verify", "result", "--case", "1", "--cycle", "1", "--head", head, "--json"]
            (artifacts / "launch.log").write_text("Application started\n")
            launch = cli(*args, "--steps-json", json.dumps([
                {"step": "action", "outcome": "passed", "capture": "launch.log"},
            ]))
            assert launch.returncode != 0 and "steps" in launch.stderr, (
                "[build#step-evidence] launch alone must not pass the complete case", launch.stderr, launch.stdout
            )
            st = load_state(ref)
            cases = st["plan"]["done_cases"]
            cfg = st["run"]
            assert verification_problems(cfg, cases) == []
            for field, placeholder in (
                ("setup", "TODO"), ("action", "tbd."), ("expected", "<observable effect>"),
                ("cleanup", "Placeholder"), ("interactions", ["Enter A", "<submit search>"]),
                ("mocks", ["TBD"]),
            ):
                incomplete = deepcopy(cfg)
                incomplete["verification"]["1"][field] = placeholder
                assert any(issue.startswith(f'verification."1".{field}') for issue in verification_problems(incomplete, cases)), (
                    "[planning#complete-run-contract] scenario fields and steps must be concrete", field, placeholder
                )
            other = deepcopy(cfg)
            other["requirements"] = {"simulator": "Start the tablet simulator"}
            assert any("database" in issue for issue in verification_problems(other, cases))
            other["verification"]["1"]["needs"] = ["simulator"]
            assert verification_problems(other, cases) == []
            standalone = deepcopy(cfg)
            standalone["verification"]["1"].update(action="Run the widget search command for A", interactions=[])
            assert verification_problems(standalone, cases) == []
            del standalone["verification"]["1"]["interactions"]
            assert any("interactions" in issue for issue in verification_problems(standalone, cases))

            brief = json.loads(cli("review", "verify", "brief", "--json", check=True).stdout)
            instructions = Path(brief["brief"]).read_text()
            for text in ("Load widget fixtures", "Start the isolated search server", "Enter A", "Remove the seeded widget"):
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
            assert "bad-steps" in record(steps[:-1]).stderr
            assert "bad-steps" in record([*steps, steps[-1]]).stderr
            assert "bad-steps" in record([steps[1], steps[0], *steps[2:]]).stderr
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


if __name__ == "__main__":
    unittest.main()
