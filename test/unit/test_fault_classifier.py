"""Behavioral tests for pure Layer-0 check fault classification and requirement scoping."""

from __future__ import annotations

import unittest

from runweld.core.baseline import _command_step_id
from runweld.core.fault_classifier import (
    CHECK_CLASSIFICATIONS,
    baseline_is_clean,
    check_failure_blocks_review,
    check_failure_routes_to_fix,
    classify_baseline_shell_failure,
    classify_check_failure,
    normalize_error_signature,
)
from runweld.core.verification import cases_requiring


def _baseline_with_accepted(
    cmd: str,
    *,
    detail: str,
    exit_code: int = 1,
    error_signature: str | None = None,
    accepted: bool = True,
    scope_fp: str = "fp-1",
    base_sha: str = "a" * 40,
) -> dict:
    step_id = _command_step_id("check", cmd)
    step = {
        "id": step_id,
        "kind": "check",
        "label": cmd,
        "command": cmd,
        "status": "failed",
        "fault_category": "base_failure",
        "exit_code": exit_code,
        "detail": detail,
        "log_path": None,
        "base_sha": base_sha,
        "scope_fingerprint": scope_fp,
    }
    if error_signature is not None:
        step["error_signature"] = error_signature
    bl: dict = {
        "status": "passed_with_accepted_failures" if accepted else "failed",
        "base_sha": base_sha,
        "steps": {step_id: step},
        "accepted_failures": {},
    }
    if accepted:
        bl["accepted_failures"][step_id] = {
            "step": step_id,
            "step_status": "failed",
            "fault_category": "base_failure",
            "scope_fingerprint": scope_fp,
            "base_sha": base_sha,
            "reason": "Known legacy failure",
            "by": "Owner",
            "words": "Proceed anyway",
        }
    return bl


class FaultClassifierTests(unittest.TestCase):
    def test_classifies_node_abi_and_dlopen_as_environment_error(self) -> None:
        output = (
            "Error: The module '/work/node_modules/better-sqlite3/build/Release/better_sqlite3.node'\n"
            "was compiled against a different Node.js version using\n"
            "NODE_MODULE_VERSION 115. This version of Node.js requires\n"
            "NODE_MODULE_VERSION 127. Please try re-compiling or re-installing\n"
            "    at Module._extensions..node (node:internal/modules/cjs/loader:1586:18)\n"
            "code: 'ERR_DLOPEN_FAILED'\n"
        )
        res = classify_check_failure(
            cmd="npm test",
            exit_code=1,
            output=output,
            log_path="/tmp/attempt-1.log",
            baseline={"status": "passed", "steps": {}, "accepted_failures": {}},
        )
        self.assertEqual(res["classification"], "environment_error")
        self.assertIn(res["classification"], CHECK_CLASSIFICATIONS)
        self.assertIsNone(res["baseline_match"])
        self.assertIsNone(res["uncertainty"])
        self.assertEqual(res["evidence"]["log_path"], "/tmp/attempt-1.log")
        self.assertIn("NODE_MODULE_VERSION", res["evidence"]["excerpt"])
        self.assertTrue(res["reason"])
        self.assertTrue(res["next_step"])
        self.assertFalse(check_failure_routes_to_fix(res["classification"], baseline={"status": "passed"}, cmd="npm test"))
        self.assertTrue(check_failure_blocks_review(res["classification"], baseline={"status": "passed"}, cmd="npm test"))

    def test_classifies_missing_binary_service_disk_and_permission_as_environment_error(self) -> None:
        cases = [
            ("pytest", 127, "sh: 1: pytest: not found"),
            ("python3 -m pytest", 1, "/usr/bin/python3: No module named pytest"),
            ("npm test", 1, "Error: connect ECONNREFUSED 127.0.0.1:5432"),
            ("docker compose ps", 1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"),
            ("npm run build", 1, "ENOSPC: no space left on device, write"),
            ("./scripts/test", 126, "sh: 1: ./scripts/test: Permission denied"),
            ("xcodebuild test", 1, "Unable to boot the Simulator: CoreSimulatorService unavailable"),
        ]
        for cmd, code, out in cases:
            with self.subTest(cmd=cmd, code=code):
                res = classify_check_failure(cmd=cmd, exit_code=code, output=out)
                self.assertEqual(res["classification"], "environment_error", f"{cmd}: {res}")

    def test_classifies_transient_network_timeout_http_and_lock_errors(self) -> None:
        cases = [
            ("npm test", 1, "FetchError: request failed, reason: getaddrinfo EAI_AGAIN registry.npmjs.org"),
            ("pytest", 1, "TimeoutError: ETIMEDOUT connecting to upstream"),
            ("curl -f https://api.test", 1, "HTTP 503 Service Unavailable"),
            ("curl -f https://api.test", 1, "502 Bad Gateway"),
            ("curl -f https://api.test", 1, "504 Gateway Timeout"),
            ("npm test", 1, "Error: read ECONNRESET"),
            ("pytest", 1, "sqlite3.OperationalError: database is locked"),
            ("scripts/test", 124, "Check timed out"),
            ("git status", 128, "fatal: Unable to create '.git/index.lock': File exists."),
        ]
        for cmd, code, out in cases:
            with self.subTest(cmd=cmd, out=out):
                res = classify_check_failure(cmd=cmd, exit_code=code, output=out)
                self.assertEqual(res["classification"], "transient_error", f"{out}: {res}")
                self.assertFalse(check_failure_routes_to_fix(res["classification"], baseline={"status": "passed"}, cmd=cmd))
                self.assertTrue(check_failure_blocks_review(res["classification"], baseline={"status": "passed"}, cmd=cmd))

    def test_classifies_ordinary_code_failures_on_exit_one(self) -> None:
        cases = [
            ("pytest", 1, "FAILED tests/test_math.py::test_add - AssertionError: assert 3 == 4"),
            ("scripts/check", 1, "src/app.py:12:1: F401 `os` imported but unused\nFound 1 error."),
            ("pyright", 1, "src/app.py:4:10 - error: Argument of type 'str' cannot be assigned (reportArgumentType)\n1 error, 0 warnings"),
            ("npm test", 1, "FAIL src/sum.test.ts\nExpected: 4\nReceived: 5"),
            ("cargo test", 1, "test result: FAILED. 0 passed; 1 failed;"),
            ("python3 -m unittest", 1, "Traceback (most recent call last):\n  File \"src/app.py\", line 2\nNameError: name 'foo' is not defined"),
            ("tsc --noEmit", 2, "src/index.ts(10,5): error TS2322: Type 'string' is not assignable to type 'number'."),
        ]
        for cmd, code, out in cases:
            with self.subTest(cmd=cmd):
                res = classify_check_failure(cmd=cmd, exit_code=code, output=out)
                self.assertEqual(res["classification"], "code_failure", f"{cmd}: {res}")
                self.assertIsNone(res["uncertainty"])
                self.assertTrue(check_failure_routes_to_fix(res["classification"], baseline=None, cmd=cmd))
                self.assertFalse(check_failure_blocks_review(res["classification"], baseline=None, cmd=cmd))

    def test_matches_accepted_baseline_failure_by_command_and_normalized_signature_only(self) -> None:
        cmd = "pytest"
        baseline_out = "2026-12-23T10:00:00Z FAILED tests/test_legacy.py::test_old - AssertionError: expected 1 == 2 (0.12s)"
        bl = _baseline_with_accepted(
            cmd,
            detail="FAILED tests/test_legacy.py::test_old - AssertionError: expected 1 == 2",
            error_signature=normalize_error_signature(baseline_out),
        )
        # Same failure with different timestamp/duration -> known_baseline_failure
        review_same = "2026-12-23T12:34:56Z FAILED tests/test_legacy.py::test_old - AssertionError: expected 1 == 2 (0.45s)"
        res_same = classify_check_failure(cmd=cmd, exit_code=1, output=review_same, baseline=bl)
        self.assertEqual(res_same["classification"], "known_baseline_failure")
        self.assertEqual(res_same["baseline_match"], _command_step_id("check", cmd))
        self.assertFalse(check_failure_routes_to_fix(res_same["classification"], baseline=bl, cmd=cmd))
        self.assertFalse(check_failure_blocks_review(res_same["classification"], baseline=bl, cmd=cmd))

        # Different failure on the SAME command -> code_failure (new regression!)
        review_new = "FAILED tests/test_new_feature.py::test_added - AssertionError: expected True is False"
        res_new = classify_check_failure(cmd=cmd, exit_code=1, output=review_new, baseline=bl)
        self.assertEqual(res_new["classification"], "code_failure")
        self.assertIsNone(res_new["baseline_match"])
        self.assertTrue(check_failure_routes_to_fix(res_new["classification"], baseline=bl, cmd=cmd))

        # Same failure when NOT accepted on baseline -> NOT known_baseline_failure
        bl_unaccepted = _baseline_with_accepted(
            cmd,
            detail="FAILED tests/test_legacy.py::test_old - AssertionError: expected 1 == 2",
            error_signature=normalize_error_signature(baseline_out),
            accepted=False,
        )
        res_unacc = classify_check_failure(cmd=cmd, exit_code=1, output=review_same, baseline=bl_unaccepted)
        self.assertEqual(res_unacc["classification"], "code_failure")
        self.assertIsNone(res_unacc["baseline_match"])

    def test_ambiguous_failure_surfaces_unknown_uncertainty_and_respects_baseline_health(self) -> None:
        # Missing baseline + ambiguous output -> unknown, blocks review, does NOT route to Fix
        res_no_bl = classify_check_failure(cmd="scripts/custom-check", exit_code=1, output="something went wrong", baseline=None)
        self.assertEqual(res_no_bl["classification"], "unknown")
        self.assertIsNotNone(res_no_bl["uncertainty"])
        self.assertIn("baseline", res_no_bl["uncertainty"].lower())
        self.assertFalse(baseline_is_clean(None, "scripts/custom-check"))
        self.assertFalse(check_failure_routes_to_fix(res_no_bl["classification"], baseline=None, cmd="scripts/custom-check"))
        self.assertTrue(check_failure_blocks_review(res_no_bl["classification"], baseline=None, cmd="scripts/custom-check"))

        # Clean passing baseline + ambiguous output -> unknown with uncertainty, routes to Fix (does not block)
        clean_bl = {"status": "passed", "steps": {}, "accepted_failures": {}}
        res_clean = classify_check_failure(cmd="scripts/custom-check", exit_code=1, output="something went wrong", baseline=clean_bl)
        self.assertEqual(res_clean["classification"], "unknown")
        self.assertIsNotNone(res_clean["uncertainty"])
        self.assertTrue(baseline_is_clean(clean_bl, "scripts/custom-check"))
        self.assertTrue(check_failure_routes_to_fix(res_clean["classification"], baseline=clean_bl, cmd="scripts/custom-check"))
        self.assertFalse(check_failure_blocks_review(res_clean["classification"], baseline=clean_bl, cmd="scripts/custom-check"))

    def test_baseline_shell_classifier_shares_layer0_rules(self) -> None:
        self.assertEqual(classify_baseline_shell_failure(127, "sh: 1: ./missing.sh: not found"), "config_error")
        self.assertEqual(
            classify_baseline_shell_failure(1, "ERR_DLOPEN_FAILED: NODE_MODULE_VERSION 115 != 127"),
            "environment_error",
        )
        self.assertEqual(
            classify_baseline_shell_failure(1, "FAILED tests/test_a.py::test_x - AssertionError"),
            "base_failure",
        )
        self.assertEqual(classify_baseline_shell_failure(1, "setup broke", is_setup=True), "environment_error")

    def test_requirement_unavailability_scopes_only_dependent_done_cases(self) -> None:
        run_cfg = {
            "requirements": {
                "simulator": "Boot iOS simulator",
                "db": "Start local postgres",
            },
            "verification": {
                "1": {"needs": ["simulator"], "setup": "s", "action": "a", "interactions": [], "expected": "e", "cleanup": "c", "mocks": []},
                "2": {"needs": [], "setup": "s", "action": "a", "interactions": [], "expected": "e", "cleanup": "c", "mocks": []},
                "3": {"needs": ["db"], "setup": "s", "action": "a", "interactions": [], "expected": "e", "cleanup": "c", "mocks": []},
            },
        }
        done_cases = [
            {"n": 1, "text": "Simulator test", "manual": False},
            {"n": 2, "text": "CLI test", "manual": False},
            {"n": 3, "text": "DB test", "manual": False},
            {"n": 4, "text": "Manual check", "manual": True},
        ]
        blocked, unaffected = cases_requiring(run_cfg, done_cases, {"simulator"})
        self.assertEqual(blocked, [1])
        self.assertEqual(unaffected, [2, 3])


if __name__ == "__main__":
    unittest.main()
