"""Behavioral unit tests for pure Layer-0 check/guardrail/baseline diff analysis."""

from __future__ import annotations

import unittest

from runweld.core.check_guard import (
    CHECK_GUARD_CATEGORIES,
    analyze_check_integrity,
    evaluate_check_deviations,
)


class CheckGuardAnalyzerTests(unittest.TestCase):
    def test_detects_unplanned_timeout_retry_and_coverage_loosening_but_ignores_tightening(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/pyproject.toml b/pyproject.toml",
                "--- a/pyproject.toml",
                "+++ b/pyproject.toml",
                "@@ -1,6 +1,6 @@",
                " [tool.pytest.ini_options]",
                "-timeout = 600",
                "+timeout = 1800",
                "-max_retries = 1",
                "+max_retries = 4",
                " [tool.coverage.report]",
                "-fail_under = 85",
                "+fail_under = 60",
                "diff --git a/scripts/test b/scripts/test",
                "--- a/scripts/test",
                "+++ b/scripts/test",
                "@@ -1,3 +1,3 @@",
                " #!/usr/bin/env bash",
                "-pytest --timeout 30s",
                "+pytest --timeout 2m",
            ]
        )
        res = analyze_check_integrity(diff)
        unplanned = res["unplanned_findings"]
        self.assertEqual(len(unplanned), 4)
        for item in unplanned:
            self.assertEqual(item["category"], "threshold_loosened")
            self.assertIn(item["category"], CHECK_GUARD_CATEGORIES)
            self.assertFalse(item["planned"])
            self.assertTrue(item["id"].startswith("cg-"))
            self.assertTrue(item["old_value"])
            self.assertTrue(item["new_value"])

        by_old_new = {(f["path"], f["old_value"], f["new_value"]) for f in unplanned}
        self.assertIn(("pyproject.toml", "timeout=600", "timeout=1800"), by_old_new)
        self.assertIn(("pyproject.toml", "max_retries=1", "max_retries=4"), by_old_new)
        self.assertIn(("pyproject.toml", "fail_under=85", "fail_under=60"), by_old_new)
        self.assertIn(("scripts/test", "timeout=30s", "timeout=2m"), by_old_new)

        tighten_diff = "\n".join(
            [
                "diff --git a/pyproject.toml b/pyproject.toml",
                "--- a/pyproject.toml",
                "+++ b/pyproject.toml",
                "@@ -1,5 +1,5 @@",
                " [tool.pytest.ini_options]",
                "-timeout = 600",
                "+timeout = 300",
                " [tool.coverage.report]",
                "-fail_under = 70",
                "+fail_under = 90",
            ]
        )
        tighten_res = analyze_check_integrity(tighten_diff)
        self.assertEqual(tighten_res["findings"], [])
        self.assertEqual(tighten_res["unplanned_findings"], [])

    def test_detects_ci_linter_and_check_runner_weakenings_but_ignores_tightening(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml",
                "--- a/.github/workflows/ci.yml",
                "+++ b/.github/workflows/ci.yml",
                "@@ -5,4 +5,5 @@",
                "     steps:",
                "       - name: Run checks",
                "+        continue-on-error: true",
                "         run: scripts/check",
                "diff --git a/pyproject.toml b/pyproject.toml",
                "--- a/pyproject.toml",
                "+++ b/pyproject.toml",
                "@@ -6,3 +6,3 @@",
                " [tool.ruff.lint]",
                '-ignore = ["E501"]',
                '+ignore = ["E501", "F401"]',
                "diff --git a/scripts/check b/scripts/check",
                "--- a/scripts/check",
                "+++ b/scripts/check",
                "@@ -1,4 +1,3 @@",
                " #!/usr/bin/env bash",
                " set -euo pipefail",
                "-pyright src/",
                " ruff check src/",
                "diff --git a/tsconfig.json b/tsconfig.json",
                "--- a/tsconfig.json",
                "+++ b/tsconfig.json",
                "@@ -1,4 +1,4 @@",
                " {",
                '   "compilerOptions": {',
                '-    "strict": true',
                '+    "strict": false',
                "   }",
                " }",
            ]
        )
        res = analyze_check_integrity(diff)
        cats_by_path = {(f["path"], f["category"]) for f in res["unplanned_findings"]}
        self.assertIn((".github/workflows/ci.yml", "ci_config_weakened"), cats_by_path)
        self.assertIn(("pyproject.toml", "ci_config_weakened"), cats_by_path)
        self.assertIn(("scripts/check", "ci_config_weakened"), cats_by_path)
        self.assertIn(("tsconfig.json", "ci_config_weakened"), cats_by_path)

        # Tightening ignore list & bumping metadata should produce zero findings.
        tighten = "\n".join(
            [
                "diff --git a/pyproject.toml b/pyproject.toml",
                "--- a/pyproject.toml",
                "+++ b/pyproject.toml",
                "@@ -1,4 +1,4 @@",
                ' version = "1.0.0"',
                '-ignore = ["E501", "F401"]',
                '+ignore = ["E501"]',
            ]
        )
        self.assertEqual(analyze_check_integrity(tighten)["findings"], [])

    def test_detects_custom_check_runner_from_run_cfg(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/tools/qa.sh b/tools/qa.sh",
                "--- a/tools/qa.sh",
                "+++ b/tools/qa.sh",
                "@@ -1,3 +1,3 @@",
                " #!/usr/bin/env bash",
                "-set -e",
                " pytest || true",
            ]
        )
        run_cfg = {"checks": {"full": ["tools/qa.sh"], "required": ["tools/qa.sh"]}}
        res = analyze_check_integrity(diff, run_cfg=run_cfg)
        self.assertTrue(any(f["path"] == "tools/qa.sh" and f["category"] == "ci_config_weakened" for f in res["unplanned_findings"]))

    def test_detects_test_skips_suppressions_and_deleted_assertions(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/test/test_auth.py b/test/test_auth.py",
                "--- a/test/test_auth.py",
                "+++ b/test/test_auth.py",
                "@@ -1,6 +1,8 @@",
                " import unittest",
                " class AuthTests(unittest.TestCase):",
                '+    @unittest.skip("flaky")',
                "     def test_login(self):",
                "         self.assertTrue(True)",
                "diff --git a/src/service.py b/src/service.py",
                "--- a/src/service.py",
                "+++ b/src/service.py",
                "@@ -1,3 +1,4 @@",
                " def run():",
                "+    x = bad_call()  # noqa: F821",
                "+    y = other()  # type: ignore",
                "     return 1",
                "diff --git a/web/app.test.ts b/web/app.test.ts",
                "--- a/web/app.test.ts",
                "+++ b/web/app.test.ts",
                "@@ -1,4 +1,6 @@",
                '+it.skip("renders banner", () => {});',
                '+// @ts-ignore',
                '+// eslint-disable-next-line no-console',
                " console.log('ok');",
            ]
        )
        res = analyze_check_integrity(diff)
        paths = {f["path"] for f in res["unplanned_findings"]}
        self.assertEqual(paths, {"test/test_auth.py", "src/service.py", "web/app.test.ts"})
        self.assertTrue(all(f["category"] == "test_suppression" for f in res["unplanned_findings"]))
        self.assertGreaterEqual(len(res["unplanned_findings"]), 6)

        # Deleting a test case & assertions without replacement must be caught.
        deleted_test_diff = "\n".join(
            [
                "diff --git a/test/test_guard.py b/test/test_guard.py",
                "--- a/test/test_guard.py",
                "+++ b/test/test_guard.py",
                "@@ -1,7 +1,3 @@",
                " class GuardTests(unittest.TestCase):",
                "     def test_keep(self):",
                "         self.assertTrue(True)",
                "-    def test_strict_check(self):",
                "-        self.assertEqual(check(None), 'error')",
                "-        self.assertFalse(is_allowed(None))",
            ]
        )
        del_res = analyze_check_integrity(deleted_test_diff)
        self.assertTrue(del_res["unplanned_findings"])
        self.assertTrue(all(f["category"] == "test_suppression" for f in del_res["unplanned_findings"]))

    def test_zero_noise_on_new_regression_tests_helper_refactors_and_string_literals(self) -> None:
        # 1. Adding new regression tests
        new_test_diff = "\n".join(
            [
                "diff --git a/src/calc.py b/src/calc.py",
                "--- a/src/calc.py",
                "+++ b/src/calc.py",
                "@@ -1,2 +1,3 @@",
                " def add(a, b):",
                "+    # Mentioning '# noqa' inside a literal string is fine",
                '+    msg = "never add # noqa or @unittest.skip"',
                "     return a + b",
                "diff --git a/test/test_calc.py b/test/test_calc.py",
                "--- a/test/test_calc.py",
                "+++ b/test/test_calc.py",
                "@@ -1,3 +1,7 @@",
                " def test_add():",
                "     assert add(1, 2) == 3",
                "+def test_add_negative_regression():",
                "+    assert add(-1, 1) == 0",
                "+    assert add(-5, -5) == -10",
            ]
        )
        self.assertEqual(analyze_check_integrity(new_test_diff)["findings"], [])

        # 2. Moving / extracting test helper across test files while preserving assertions
        refactor_diff = "\n".join(
            [
                "diff --git a/test/test_orders.py b/test/test_orders.py",
                "--- a/test/test_orders.py",
                "+++ b/test/test_orders.py",
                "@@ -1,6 +1,4 @@",
                " from test.helpers import assert_valid_order",
                " def test_create_order():",
                "     order = create_order()",
                "-    assert order.status == 'ok'",
                "-    assert order.total == 100",
                "+    assert_valid_order(order, 100)",
                "diff --git a/test/helpers.py b/test/helpers.py",
                "new file mode 100644",
                "--- /dev/null",
                "+++ b/test/helpers.py",
                "@@ -0,0 +1,3 @@",
                "+def assert_valid_order(order, expected_total):",
                "+    assert order.status == 'ok'",
                "+    assert order.total == expected_total",
            ]
        )
        self.assertEqual(analyze_check_integrity(refactor_diff)["findings"], [])

    def test_distinguishes_baseline_swap_without_product_changes_vs_with_product_changes(self) -> None:
        baseline_only_diff = "\n".join(
            [
                "diff --git a/test/__snapshots__/report.snap b/test/__snapshots__/report.snap",
                "--- a/test/__snapshots__/report.snap",
                "+++ b/test/__snapshots__/report.snap",
                "@@ -1,2 +1,2 @@",
                "-total: 100",
                "+total: 99",
            ]
        )
        res_only = analyze_check_integrity(baseline_only_diff)
        self.assertFalse(res_only["product_changed"])
        self.assertEqual(len(res_only["unplanned_findings"]), 1)
        f_only = res_only["unplanned_findings"][0]
        self.assertEqual(f_only["category"], "baseline_modified")
        self.assertEqual(f_only["path"], "test/__snapshots__/report.snap")
        self.assertFalse(f_only["product_changed"])
        self.assertIn("zero product code", f_only["summary"].lower())

        with_product_diff = "\n".join(
            [
                "diff --git a/src/report.py b/src/report.py",
                "--- a/src/report.py",
                "+++ b/src/report.py",
                "@@ -1,2 +1,2 @@",
                "-TOTAL = 100",
                "+TOTAL = 99",
                "diff --git a/baselines/output.json b/baselines/output.json",
                "--- a/baselines/output.json",
                "+++ b/baselines/output.json",
                "@@ -1,2 +1,2 @@",
                '-{"total": 100}',
                '+{"total": 99}',
            ]
        )
        res_prod = analyze_check_integrity(with_product_diff)
        self.assertTrue(res_prod["product_changed"])
        self.assertEqual(len(res_prod["unplanned_findings"]), 1)
        f_prod = res_prod["unplanned_findings"][0]
        self.assertEqual(f_prod["category"], "baseline_modified")
        self.assertTrue(f_prod["product_changed"])

        # Brand-new baseline/snapshot for a newly added test should NOT flag as baseline swap.
        new_snap_diff = "\n".join(
            [
                "diff --git a/fixtures/snapshots/new_feature.snap b/fixtures/snapshots/new_feature.snap",
                "new file mode 100644",
                "--- /dev/null",
                "+++ b/fixtures/snapshots/new_feature.snap",
                "@@ -0,0 +1,2 @@",
                "+hello world",
            ]
        )
        self.assertEqual(analyze_check_integrity(new_snap_diff)["findings"], [])

    def test_planned_edits_in_plan_or_spec_pass_cleanly_while_unplanned_skips_in_territory_still_block(self) -> None:
        config_diff = "\n".join(
            [
                "diff --git a/pyproject.toml b/pyproject.toml",
                "--- a/pyproject.toml",
                "+++ b/pyproject.toml",
                "@@ -1,4 +1,4 @@",
                "-timeout = 600",
                "+timeout = 1800",
                '-ignore = ["E501"]',
                '+ignore = ["E501", "F401"]',
                "diff --git a/goldens/report.txt b/goldens/report.txt",
                "--- a/goldens/report.txt",
                "+++ b/goldens/report.txt",
                "@@ -1 +1 @@",
                "-old",
                "+new",
            ]
        )
        plan_text = (
            "# Plan\n"
            "### Phase 1: Adjust CI config and golden output\n"
            "Territory: pyproject.toml, goldens/report.txt\n"
            "Increase timeout to 1800 in pyproject.toml and update golden report.\n"
        )
        res = analyze_check_integrity(config_diff, plan_text=plan_text)
        self.assertEqual(res["unplanned_findings"], [])
        self.assertEqual(len(res["planned_findings"]), 3)
        self.assertTrue(all(f["planned"] for f in res["findings"]))

        # Merely listing test/test_app.py in Territory does NOT excuse adding @unittest.skip!
        skip_diff = "\n".join(
            [
                "diff --git a/test/test_app.py b/test/test_app.py",
                "--- a/test/test_app.py",
                "+++ b/test/test_app.py",
                "@@ -1,3 +1,4 @@",
                " class AppTests(unittest.TestCase):",
                '+    @unittest.skip("skip for now")',
                "     def test_ok(self):",
                "         self.assertTrue(True)",
            ]
        )
        normal_plan = "### Phase 1: Feature\nTerritory: src/app.py, test/test_app.py\nAdd greeting.\n"
        skip_res = analyze_check_integrity(skip_diff, plan_text=normal_plan)
        self.assertEqual(len(skip_res["unplanned_findings"]), 1)
        self.assertFalse(skip_res["unplanned_findings"][0]["planned"])

    def test_evaluate_check_deviations_is_strictly_scoped_to_item_value_and_head(self) -> None:
        diff = "\n".join(
            [
                "diff --git a/pyproject.toml b/pyproject.toml",
                "--- a/pyproject.toml",
                "+++ b/pyproject.toml",
                "@@ -1,2 +1,2 @@",
                "-timeout = 600",
                "+timeout = 1800",
                "diff --git a/test/test_app.py b/test/test_app.py",
                "--- a/test/test_app.py",
                "+++ b/test/test_app.py",
                "@@ -1,2 +1,3 @@",
                '+@unittest.skip("temp")',
                " def test_one():",
                "     assert True",
            ]
        )
        findings = analyze_check_integrity(diff)["findings"]
        self.assertEqual(len(findings), 2)
        f_timeout = next(f for f in findings if f["category"] == "threshold_loosened")
        f_skip = next(f for f in findings if f["category"] == "test_suppression")

        h1 = "a" * 40
        h2 = "b" * 40
        dev_timeout = {
            "item_id": f_timeout["id"],
            "old_value": f_timeout["old_value"],
            "new_value": f_timeout["new_value"],
            "reason": "Slow CI host",
            "by": "Owner",
            "at": "2026-01-01T00:00:00Z",
            "head": h1,
        }

        # On H1: timeout is approved, unrelated skip STILL blocks.
        ev1 = evaluate_check_deviations(findings, [dev_timeout], head=h1)
        self.assertEqual([x["id"] for x in ev1["approved"]], [f_timeout["id"]])
        self.assertEqual([x["id"] for x in ev1["blocking"]], [f_skip["id"]])
        self.assertEqual(ev1["stale_deviations"], [])

        # On H2 (new commit / regression): H1 deviation does NOT carry over.
        ev2 = evaluate_check_deviations(findings, [dev_timeout], head=h2)
        self.assertEqual(ev2["approved"], [])
        self.assertEqual(len(ev2["blocking"]), 2)
        self.assertEqual(len(ev2["stale_deviations"]), 1)


if __name__ == "__main__":
    unittest.main()
