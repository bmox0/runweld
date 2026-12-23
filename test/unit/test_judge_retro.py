"""Behavioral unit tests for Judge `retro` schema validation and pure retrospective lesson analysis."""

from __future__ import annotations

import unittest

from runweld.core.retro import (
    analyze_task_retro,
    classify_lesson_scope,
    evaluate_retro_recommendation,
    extract_existing_lesson_keys,
    format_lesson_entry,
    parse_apply_selection,
    sanitize_retro_text,
)
from runweld.core.structured import (
    StructuredValidationError,
    format_output_schema,
    validate_judge,
)
from runweld.errors import RunweldError


def _pass_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "verdict": "pass",
        "report": "All checks and review passed.",
        "predicted": "pass",
        "retro": "no",
        "retro_reason": None,
        "decisions": [],
        "changes": [{"behavior": "Updated search filter", "plan_ref": "Phase 1"}],
    }
    base.update(overrides)
    return base


class TestJudgeRetroSchemaContract(unittest.TestCase):
    def test_pass_requires_retro_flag_and_validates_reason(self) -> None:
        # Missing retro on pass -> rejected.
        missing = _pass_payload()
        missing.pop("retro")
        with self.assertRaises(StructuredValidationError) as ctx_missing:
            validate_judge(missing, is_first=True, open_item_ids=[])
        self.assertIn("'retro'", str(ctx_missing.exception))

        # Invalid retro value -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_invalid:
            validate_judge(_pass_payload(retro="maybe"), is_first=True, open_item_ids=[])
        self.assertIn("'retro'", str(ctx_invalid.exception))

        # retro="yes" without retro_reason -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_no_reason:
            validate_judge(_pass_payload(retro="yes", retro_reason=None), is_first=True, open_item_ids=[])
        self.assertIn("'retro_reason'", str(ctx_no_reason.exception))

        # retro="yes" with blank or multiline retro_reason -> rejected.
        with self.assertRaises(StructuredValidationError):
            validate_judge(_pass_payload(retro="yes", retro_reason="   "), is_first=True, open_item_ids=[])
        with self.assertRaises(StructuredValidationError):
            validate_judge(_pass_payload(retro="yes", retro_reason="line one\nline two"), is_first=True, open_item_ids=[])

        # Valid retro="yes" with 1-line reason -> accepted and trimmed.
        parsed_yes = validate_judge(
            _pass_payload(retro="yes", retro_reason="  Verification fixture lacked empty-state rows  "),
            is_first=True,
            open_item_ids=[],
        )
        self.assertEqual(parsed_yes["retro"], "yes")
        self.assertEqual(parsed_yes["retro_reason"], "Verification fixture lacked empty-state rows")

        # Valid retro="no" with null reason -> accepted.
        parsed_no = validate_judge(_pass_payload(retro="no", retro_reason=None), is_first=True, open_item_ids=[])
        self.assertEqual(parsed_no["retro"], "no")
        self.assertIsNone(parsed_no["retro_reason"])

    def test_retro_is_optional_on_non_pass_verdicts_and_omitted_on_evidence_owed(self) -> None:
        round_v = validate_judge(
            {
                "verdict": "round",
                "report": "Needs fix",
                "predicted": "round",
                "decisions": [],
                "notes": [{"text": "Fix edge case", "cause": "bug"}],
            },
            is_first=True,
            open_item_ids=[],
        )
        self.assertIsNone(round_v["retro"])
        self.assertIsNone(round_v["retro_reason"])

        question_v = validate_judge(
            {
                "verdict": "question",
                "report": "Need clarification",
                "predicted": "pass",
                "decisions": [],
                "question": "Keep existing default?",
            },
            is_first=True,
            open_item_ids=[],
        )
        self.assertIsNone(question_v["retro"])

        # retro_reason without retro on non-pass verdict -> rejected.
        with self.assertRaises(StructuredValidationError):
            validate_judge(
                {
                    "verdict": "question",
                    "report": "Need clarification",
                    "predicted": "pass",
                    "decisions": [],
                    "question": "Keep existing default?",
                    "retro_reason": "Orphan reason",
                },
                is_first=True,
                open_item_ids=[],
            )

        owed_v = validate_judge(
            {"verdict": "evidence-owed", "report": "Need verify", "owed": "verify", "cases": [1]},
            is_first=True,
            open_item_ids=[],
        )
        self.assertEqual(owed_v["verdict"], "evidence-owed")
        self.assertNotIn("retro", owed_v)

        schema_md = format_output_schema("judge", is_first=True, open_item_ids=[])
        self.assertIn('"retro"', schema_md)
        self.assertIn('"retro_reason"', schema_md)


class TestRetroRecommendationAndAnalysis(unittest.TestCase):
    def test_recommendation_is_silent_for_clean_tasks_and_active_on_judge_or_human_signals(self) -> None:
        clean_state = {
            "judge": {"verdicts": [{"kind": "pass", "retro": "no", "retro_reason": None}]},
            "notes": [],
            "rounds": [],
        }
        rec_clean = evaluate_retro_recommendation("clean-task", clean_state)
        self.assertFalse(rec_clean["recommended"])
        self.assertIsNone(rec_clean["reason"])
        self.assertEqual(rec_clean["command"], "runweld finish retro clean-task")

        # Dropped human note with retro="no" still stays silent.
        dropped_state = {
            "judge": {"verdicts": [{"kind": "pass", "retro": "no", "retro_reason": None}]},
            "notes": [{"n": 1, "author": "human", "status": "dropped", "cause": "bug", "text": "Nevermind"}],
            "rounds": [],
        }
        self.assertFalse(evaluate_retro_recommendation("dropped-task", dropped_state)["recommended"])

        # Judge retro="yes" triggers recommendation with Judge's reason.
        judge_yes_state = {
            "judge": {
                "verdicts": [
                    {"kind": "pass", "retro": "yes", "retro_reason": "Missing fixture rows hid pagination bug"}
                ]
            },
            "notes": [],
            "rounds": [],
        }
        rec_yes = evaluate_retro_recommendation("flagged-task", judge_yes_state)
        self.assertTrue(rec_yes["recommended"])
        self.assertIn("Missing fixture rows hid pagination bug", rec_yes["reason"])
        self.assertEqual(rec_yes["command"], "runweld finish retro flagged-task")

        # Judge retro="no" + human-gate note/round still triggers recommendation.
        human_caught_state = {
            "judge": {"verdicts": [{"kind": "pass", "retro": "no", "retro_reason": None}]},
            "notes": [{"n": 1, "author": "human", "status": "resolved", "cause": "bug", "text": "Crash on empty input"}],
            "rounds": [{"n": 1, "kind": "human", "status": "done", "notes": [1]}],
        }
        rec_human = evaluate_retro_recommendation("human-task", human_caught_state)
        self.assertTrue(rec_human["recommended"])
        self.assertEqual(rec_human["human_gate_notes"], 1)
        self.assertEqual(rec_human["human_gate_rounds"], 1)

    def test_sanitization_and_scope_routing_protect_secrets_paths_and_shared_lessons(self) -> None:
        raw = (
            "Failed at /Users/alice/work/acme/src/checkout.ts with "
            "API_KEY=supersecretvalue1234 and Bearer tok_abcdefghij1234 "
            "and literal_secret_xyz987 against https://bob:hunter2@db.internal/app"
        )
        cleaned = sanitize_retro_text(
            raw,
            secrets=("literal_secret_xyz987",),
            forbidden_roots=("/Users/alice/work/acme",),
        )
        self.assertNotIn("/Users/alice", cleaned)
        self.assertNotIn("supersecretvalue1234", cleaned)
        self.assertNotIn("tok_abcdefghij1234", cleaned)
        self.assertNotIn("literal_secret_xyz987", cleaned)
        self.assertNotIn("hunter2", cleaned)
        self.assertIn("src/checkout.ts", cleaned)
        self.assertIn("[redacted]", cleaned)

        # Project-specific stack / E2E / file path -> ALWAYS project scope, never shared.
        self.assertEqual(
            classify_lesson_scope("Run Playwright E2E with seeded checkout cart before judge", project_slug="shop"),
            "project",
        )
        self.assertEqual(
            classify_lesson_scope("Always check null guard in src/billing.py", project_slug="shop"),
            "project",
        )
        self.assertEqual(
            classify_lesson_scope("Confirm empty-input handling before coding", project_slug="shop", where="src/a.py:12"),
            "project",
        )

        # General cross-project workflow discipline -> shared scope.
        self.assertEqual(
            classify_lesson_scope(
                "Confirm empty-input and boundary error handling during clarify before planning",
                project_slug="demo",
            ),
            "shared",
        )

    def test_analysis_separates_missed_regressions_from_wishes_and_accepted_exceptions(self) -> None:
        state = {
            "id": "search-fix",
            "goal": "Add query filtering",
            "status": "merged",
            "plan": {"phases": [{"n": 1, "title": "Search"}], "done_cases": [{"n": 1, "text": "Search works"}]},
            "review": {"cycles": [{"id": 1, "findings": [], "results": []}]},
            "judge": {
                "verdicts": [
                    {
                        "kind": "pass",
                        "retro": "yes",
                        "retro_reason": "Missed empty-query crash caught during human acceptance",
                        "decisions": [
                            {"id": "O1", "action": "let-through", "reason": "Optional docstring suggestion accepted as-is"}
                        ],
                        "changes": [
                            {"behavior": "Added search filter", "plan_ref": "Phase 1", "unplanned_ok": False, "why": None},
                            {
                                "behavior": "Reordered imports in search module",
                                "plan_ref": None,
                                "unplanned_ok": True,
                                "why": "Satisfy linter ordering rule",
                            },
                        ],
                    }
                ],
                "land": {"verified": {"diff_accepted_note": "Intentional formatting cleanup during squash"}},
            },
            "notes": [
                {
                    "n": 1,
                    "author": "human",
                    "status": "resolved",
                    "cause": "bug",
                    "source": "P1",
                    "text": "Playwright E2E missed broken submit in src/search.ts with token=ghp_1234567890abcdef1234",
                },
                {
                    "n": 2,
                    "author": "human",
                    "status": "resolved",
                    "cause": "clarify-miss",
                    "source": "missed",
                    "text": "Confirm empty-input behavior during clarify before writing the plan",
                },
                {
                    "n": 3,
                    "author": "human",
                    "status": "task",
                    "cause": "task",
                    "source": None,
                    "text": "Add dark mode theme toggle in settings",
                },
                {
                    "n": 4,
                    "author": "human",
                    "status": "resolved",
                    "cause": "feel-ui",
                    "source": "P1",
                    "text": "Make the search button slightly rounder",
                },
            ],
            "rounds": [{"n": 1, "kind": "human", "status": "done", "notes": [1, 2, 4]}],
        }
        result = analyze_task_retro(
            task_id="search-fix",
            project_slug="shopfront",
            state=state,
            task_docs={"report.md": "# Report", "notes.md": "# Notes", "judge.md": "# Judge", "plan.md": "# Plan"},
        )
        candidates = result["candidates"]
        rules = [c["rule"] for c in candidates]
        scopes = {c["rule"]: c["scope"] for c in candidates}

        # Missed regressions become candidates with complete schema fields.
        self.assertGreaterEqual(len(candidates), 2)
        for cand in candidates:
            self.assertEqual(set(cand.keys()), {"id", "scope", "rule", "example", "why_missed", "prevention"})
            self.assertIn(cand["scope"], ("project", "shared"))
            self.assertNotIn("ghp_1234567890abcdef1234", cand["rule"] + cand["example"])

        # Project-specific Playwright/src/search.ts lesson routes to project; general clarify lesson routes to shared.
        proj_cand = next(c for c in candidates if "src/search.ts" in c["rule"])
        shared_cand = next(c for c in candidates if "empty-input behavior" in c["rule"])
        self.assertEqual(scopes[proj_cand["rule"]], "project")
        self.assertEqual(scopes[shared_cand["rule"]], "shared")

        # New wishes and subjective feel-ui tweaks are excluded, NOT turned into lessons.
        self.assertFalse(any("dark mode" in r.lower() for r in rules), rules)
        self.assertFalse(any("rounder" in r.lower() for r in rules), rules)
        wish_texts = [w["text"] for w in result["excluded"]["new_wishes"]]
        self.assertTrue(any("dark mode" in t.lower() for t in wish_texts), wish_texts)
        self.assertTrue(any("rounder" in t.lower() for t in wish_texts), wish_texts)

        # Consciously accepted exceptions are excluded, NOT turned into lessons.
        self.assertFalse(any("docstring" in r.lower() for r in rules), rules)
        self.assertFalse(any("reordered imports" in r.lower() for r in rules), rules)
        self.assertFalse(any("formatting cleanup" in r.lower() for r in rules), rules)
        exc_texts = [e["text"] for e in result["excluded"]["accepted_exceptions"]]
        self.assertTrue(any("docstring" in t.lower() for t in exc_texts), exc_texts)
        self.assertTrue(any("reordered imports" in t.lower() for t in exc_texts), exc_texts)
        self.assertTrue(any("formatting cleanup" in t.lower() for t in exc_texts), exc_texts)

    def test_clean_task_produces_zero_candidates_and_dedupe_selection_contracts(self) -> None:
        clean_state = {
            "id": "clean-1",
            "goal": "Update README wording",
            "status": "merged",
            "plan": {"phases": [{"n": 1, "title": "Docs"}], "done_cases": []},
            "review": {"cycles": [{"id": 1, "findings": [], "results": []}]},
            "judge": {"verdicts": [{"kind": "pass", "retro": "no", "retro_reason": None, "decisions": [], "changes": []}]},
            "notes": [],
            "rounds": [],
        }
        analysis = analyze_task_retro(task_id="clean-1", project_slug="demo", state=clean_state)
        self.assertEqual(analysis["candidates"], [])

        # Deduplication keys match regardless of date/tag prefix.
        cand = {
            "id": "L1",
            "scope": "shared",
            "rule": "Always verify empty-input handling before marking a phase done.",
            "example": "Empty query returned an exception.",
            "why_missed": "No boundary case was tested.",
            "prevention": "Add an empty-input test case.",
        }
        entry = format_lesson_entry(cand, task_id="t-1", date_str="2026-12-23")
        existing_md = "# Lessons\n\n" + entry
        keys = extract_existing_lesson_keys(existing_md)
        entry_other_day = format_lesson_entry(cand, task_id="t-2", date_str="2027-01-05")
        self.assertTrue(extract_existing_lesson_keys(entry_other_day) & keys)

        # Selection parsing: all, indices, IDs, dedupe, and invalid rejection.
        cands = [cand, {**cand, "id": "L2", "rule": "Second rule."}]
        self.assertEqual([c["id"] for c in parse_apply_selection("all", cands)], ["L1", "L2"])
        self.assertEqual([c["id"] for c in parse_apply_selection("2,L1,1", cands)], ["L2", "L1"])
        with self.assertRaises(RunweldError) as ctx_bad:
            parse_apply_selection("99", cands)
        self.assertEqual(ctx_bad.exception.code, "bad-apply-selection")


if __name__ == "__main__":
    unittest.main()
