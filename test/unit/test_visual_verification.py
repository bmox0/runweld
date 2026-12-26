"""Unit tests for build#visual-design-verification comparison receipts and verifier schema."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from runweld.core.structured import (
    StructuredValidationError,
    format_output_schema,
    validate_verifier,
)
from runweld.core.verification import normalize_steps
from runweld.errors import RunweldError


def _write_png(path: Path, body: bytes = b"img") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + body)
    return path


class VisualVerificationComparisonTests(unittest.TestCase):
    def test_build_visual_design_verification_valid_passing_verdicts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-vis-ok-") as td:
            artifacts = Path(td).resolve()
            _write_png(artifacts / "match.png", b"m1")
            _write_png(artifacts / "ref-upd.png", b"m2")
            _write_png(artifacts / "dev.png", b"m3")

            raw = [
                {
                    "step": "desktop-light",
                    "outcome": "passed",
                    "capture": "match.png",
                    "detail": "Matches prototype at 1280px light theme",
                    "comparison": {
                        "reference": "artifacts/prototypes/finish.png (v2)",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "conditions": "1280x800, light theme, 1x scale, top scroll",
                        "differences": None,
                        "verdict": "match",
                    },
                },
                {
                    "step": "desktop-dark",
                    "outcome": "passed",
                    "capture": "ref-upd.png",
                    "detail": "Planned reference update applied",
                    "comparison": {
                        "reference": "artifacts/prototypes/finish-dark.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "differences": "Updated badge spacing per plan phase 4",
                        "verdict": "reference_update",
                    },
                },
                {
                    "step": "mobile-light",
                    "outcome": "passed",
                    "capture": "dev.png",
                    "detail": "Owner accepted minor font fallback",
                    "comparison": {
                        "reference": "artifacts/prototypes/finish-mobile.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "conditions": "390x844, light theme, 2x scale",
                        "differences": "System sans fallback shifts line break by 2px",
                        "verdict": "accepted_deviation",
                    },
                },
            ]

            steps = normalize_steps(raw, artifacts)
            self.assertEqual(len(steps), 3)
            self.assertEqual(steps[0]["outcome"], "passed")
            self.assertEqual(
                steps[0]["comparison"],
                {
                    "reference": "artifacts/prototypes/finish.png (v2)",
                    "data_confirmed": True,
                    "conditions_comparable": True,
                    "conditions": "1280x800, light theme, 1x scale, top scroll",
                    "differences": None,
                    "verdict": "match",
                },
            )
            self.assertEqual(steps[1]["comparison"]["conditions"], None)
            self.assertEqual(steps[1]["comparison"]["verdict"], "reference_update")
            self.assertEqual(steps[2]["comparison"]["verdict"], "accepted_deviation")

            # Re-normalizing already-normalized steps must be idempotent (used by review evidence verification).
            self.assertEqual(normalize_steps(steps, artifacts), steps)

    def test_build_visual_design_verification_non_visual_step_omits_comparison(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-vis-plain-") as td:
            artifacts = Path(td).resolve()
            _write_png(artifacts / "plain.png", b"p1")
            steps = normalize_steps(
                [{"step": "run-cli", "outcome": "passed", "capture": "plain.png"}],
                artifacts,
            )
            self.assertNotIn("comparison", steps[0])
            self.assertEqual(normalize_steps(steps, artifacts), steps)

    def test_build_visual_design_verification_refuses_passing_on_bad_preconditions_or_verdict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-vis-reject-") as td:
            artifacts = Path(td).resolve()
            _write_png(artifacts / "shot.png", b"s1")

            bad_cases = [
                (
                    "data_confirmed false",
                    {
                        "reference": "prototypes/v1.png",
                        "data_confirmed": False,
                        "conditions_comparable": True,
                        "verdict": "match",
                    },
                ),
                (
                    "conditions_comparable false",
                    {
                        "reference": "prototypes/v1.png",
                        "data_confirmed": True,
                        "conditions_comparable": False,
                        "verdict": "match",
                    },
                ),
                (
                    "regression verdict",
                    {
                        "reference": "prototypes/v1.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "differences": "Header clipped by 24px",
                        "verdict": "regression",
                    },
                ),
                (
                    "not_comparable verdict",
                    {
                        "reference": "prototypes/v1.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "verdict": "not_comparable",
                    },
                ),
                (
                    "missing_data verdict",
                    {
                        "reference": "prototypes/v1.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "verdict": "missing_data",
                    },
                ),
            ]
            for label, comp in bad_cases:
                with self.subTest(label=label):
                    with self.assertRaises(RunweldError) as ctx:
                        normalize_steps(
                            [
                                {
                                    "step": "visual-check",
                                    "outcome": "passed",
                                    "capture": "shot.png",
                                    "comparison": comp,
                                }
                            ],
                            artifacts,
                        )
                    self.assertEqual(ctx.exception.code, "bad-steps")

    def test_build_visual_design_verification_failed_and_not_reached_with_explanation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-vis-fail-") as td:
            artifacts = Path(td).resolve()
            _write_png(artifacts / "reg.png", b"r1")
            _write_png(artifacts / "incomp.png", b"r2")

            steps = normalize_steps(
                [
                    {
                        "step": "regression-step",
                        "outcome": "failed",
                        "capture": "reg.png",
                        "detail": "Sidebar overflows on desktop",
                        "comparison": {
                            "reference": "prototypes/desktop.png",
                            "data_confirmed": True,
                            "conditions_comparable": True,
                            "differences": "Sticky sidebar gained an unwanted scrollbar",
                            "verdict": "regression",
                        },
                    },
                    {
                        "step": "missing-data-step",
                        "outcome": "not-reached",
                        "capture": None,
                        "detail": "Seeded screenshot fixtures were not loaded",
                        "comparison": {
                            "reference": "prototypes/desktop.png",
                            "data_confirmed": False,
                            "conditions_comparable": True,
                            "verdict": "missing_data",
                        },
                    },
                    {
                        "step": "not-comparable-step",
                        "outcome": "not-reached",
                        "capture": "incomp.png",
                        "detail": "Captured at dark theme while reference is light theme",
                        "comparison": {
                            "reference": "prototypes/desktop.png",
                            "data_confirmed": True,
                            "conditions_comparable": False,
                            "conditions": "1280x800 dark vs light reference",
                            "verdict": "not_comparable",
                        },
                    },
                ],
                artifacts,
            )
            self.assertEqual([s["outcome"] for s in steps], ["failed", "not-reached", "not-reached"])
            self.assertEqual(steps[0]["comparison"]["verdict"], "regression")
            self.assertEqual(steps[1]["comparison"]["verdict"], "missing_data")
            self.assertEqual(steps[2]["comparison"]["verdict"], "not_comparable")
            self.assertEqual(normalize_steps(steps, artifacts), steps)

            # Non-passed step without detail is still rejected
            with self.assertRaises(RunweldError) as ctx:
                normalize_steps(
                    [
                        {
                            "step": "no-detail",
                            "outcome": "not-reached",
                            "capture": None,
                            "comparison": {
                                "reference": "prototypes/desktop.png",
                                "data_confirmed": False,
                                "conditions_comparable": True,
                                "verdict": "missing_data",
                            },
                        }
                    ],
                    artifacts,
                )
            self.assertEqual(ctx.exception.code, "bad-steps")

    def test_build_visual_design_verification_requires_differences_and_validates_fields_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-vis-rules-") as td:
            artifacts = Path(td).resolve()
            _write_png(artifacts / "shot.png", b"d1")

            # Differences required for reference_update, accepted_deviation, regression
            for verdict, outcome in [
                ("reference_update", "passed"),
                ("accepted_deviation", "passed"),
                ("regression", "failed"),
            ]:
                with self.subTest(verdict=verdict):
                    with self.assertRaises(RunweldError) as ctx:
                        normalize_steps(
                            [
                                {
                                    "step": "diff-req",
                                    "outcome": outcome,
                                    "capture": "shot.png",
                                    "detail": "Explanation" if outcome != "passed" else None,
                                    "comparison": {
                                        "reference": "prototypes/v1.png",
                                        "data_confirmed": True,
                                        "conditions_comparable": True,
                                        "verdict": verdict,
                                    },
                                }
                            ],
                            artifacts,
                        )
                    self.assertEqual(ctx.exception.code, "bad-steps")

            # Invalid field types / extra keys / unknown verdict
            for label, bad_comp in [
                ("not-a-dict", "match"),
                (
                    "extra-key",
                    {
                        "reference": "p.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "verdict": "match",
                        "extra": 1,
                    },
                ),
                (
                    "empty-reference",
                    {
                        "reference": "   ",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "verdict": "match",
                    },
                ),
                (
                    "multiline-reference",
                    {
                        "reference": "a\nb",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "verdict": "match",
                    },
                ),
                (
                    "non-bool-data-confirmed",
                    {
                        "reference": "p.png",
                        "data_confirmed": 1,
                        "conditions_comparable": True,
                        "verdict": "match",
                    },
                ),
                (
                    "non-bool-conditions-comparable",
                    {
                        "reference": "p.png",
                        "data_confirmed": True,
                        "conditions_comparable": "yes",
                        "verdict": "match",
                    },
                ),
                (
                    "unknown-verdict",
                    {
                        "reference": "p.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "verdict": "close_enough",
                    },
                ),
                (
                    "empty-conditions",
                    {
                        "reference": "p.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "conditions": "   ",
                        "verdict": "match",
                    },
                ),
            ]:
                with self.subTest(label=label):
                    with self.assertRaises(RunweldError) as ctx:
                        normalize_steps(
                            [
                                {
                                    "step": "bad-field",
                                    "outcome": "passed",
                                    "capture": "shot.png",
                                    "comparison": bad_comp,
                                }
                            ],
                            artifacts,
                        )
                    self.assertEqual(ctx.exception.code, "bad-steps")

            # Secret detection across all comparison strings
            secret = "SUPER_SECRET_TOKEN_98765"
            for field in ("reference", "conditions", "differences"):
                with self.subTest(secret_in=field):
                    comp = {
                        "reference": "prototypes/v1.png",
                        "data_confirmed": True,
                        "conditions_comparable": True,
                        "conditions": "1280px light",
                        "differences": "Minor shift",
                        "verdict": "accepted_deviation",
                    }
                    comp[field] = f"leaked {secret} here"
                    with self.assertRaises(RunweldError) as ctx:
                        normalize_steps(
                            [
                                {
                                    "step": "secret-check",
                                    "outcome": "passed",
                                    "capture": "shot.png",
                                    "comparison": comp,
                                }
                            ],
                            artifacts,
                            secrets=(secret,),
                        )
                    self.assertEqual(ctx.exception.code, "secret-evidence")

    def test_validate_verifier_and_schema_support_comparison(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-vis-struct-") as td:
            artifacts = Path(td).resolve()
            _write_png(artifacts / "ok.png", b"v1")

            valid = validate_verifier(
                {
                    "summary": "Verified visual match",
                    "results": [
                        {
                            "case": 1,
                            "steps": [
                                {
                                    "step": "compare-finish",
                                    "outcome": "passed",
                                    "capture": "ok.png",
                                    "comparison": {
                                        "reference": "prototypes/finish.png",
                                        "data_confirmed": True,
                                        "conditions_comparable": True,
                                        "conditions": "1280px light",
                                        "verdict": "match",
                                    },
                                }
                            ],
                        }
                    ],
                },
                expected_cases=[1],
                artifacts=artifacts,
            )
            self.assertEqual(valid["results"][0]["outcome"], "passed")
            self.assertEqual(valid["results"][0]["steps"][0]["comparison"]["verdict"], "match")

            with self.assertRaises(StructuredValidationError):
                validate_verifier(
                    {
                        "results": [
                            {
                                "case": 1,
                                "steps": [
                                    {
                                        "step": "compare-finish",
                                        "outcome": "passed",
                                        "capture": "ok.png",
                                        "comparison": {
                                            "reference": "prototypes/finish.png",
                                            "data_confirmed": True,
                                            "conditions_comparable": True,
                                            "differences": "Broken layout",
                                            "verdict": "regression",
                                        },
                                    }
                                ],
                            }
                        ]
                    },
                    expected_cases=[1],
                    artifacts=artifacts,
                )

            schema_md = format_output_schema("verifier", expected_cases=[1])
            self.assertIn("comparison", schema_md)
            self.assertIn("reference_update", schema_md)
            self.assertIn("missing_data", schema_md)


if __name__ == "__main__":
    unittest.main()
