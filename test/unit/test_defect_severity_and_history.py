"""Behavioral unit and workflow tests for finding severity tiers, defect recurrence, and same-area churn."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from runweld.core.defect_history import analyze_defect_history
from runweld.core.io import sha256_text
from runweld.core.models import TaskRef
from runweld.core.schema import FINDING_KINDS, FINDING_SEVERITIES, initial_task_state
from runweld.core.structured import (
    StructuredValidationError,
    validate_judge,
    validate_reviewer,
)
from runweld.errors import RunweldError
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.verify import head_sha
from runweld.state import db
from runweld.state.store import load_state
from runweld.workflow.human_gate import human_gate_page_write
from runweld.workflow.judge import (
    judge_brief,
    judge_land_backup,
    judge_land_record,
    judge_land_verify,
    judge_verdict,
    record_judge_answer,
)
from runweld.workflow.review import (
    open_defects_and_failures,
    review_brief,
    review_checks_record,
    review_complete,
    review_finding,
    review_fix_brief,
    review_fix_done,
    review_fix_report,
    review_fix_start,
)
from runweld.workflow.spec_plan import compute_live_plan_revision


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path, branch: str = "task/t-sev") -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Runweld Test")
    _git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "auth.py").write_text("def check_token():\n    return True\n", encoding="utf-8")
    (repo_dir / "src" / "billing.py").write_text("def bill():\n    return 1\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base")
    base_sha = head_sha(repo_dir)

    _git(repo_dir, "checkout", "-b", branch)
    (repo_dir / "src" / "auth.py").write_text("def check_token(exp=0):\n    return exp >= 0\n", encoding="utf-8")
    _git(repo_dir, "add", "src/auth.py")
    _git(repo_dir, "commit", "-m", "feat: add token check")
    tip_sha = head_sha(repo_dir)
    return base_sha, tip_sha


def _setup_review_task(
    tmp: Path,
    *,
    task_id: str = "t-sev",
    required_checks: list[str] | None = None,
) -> tuple[TaskRef, Path, str, str]:
    repo_dir = tmp / "repo"
    base_sha, tip_sha = _init_repo(repo_dir, branch=f"task/{task_id}")
    state_dir = tmp / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
    os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
    os.environ["RUNWELD_DISABLE_FINAL_REPORT_WAKE"] = "1"
    factory_root = tmp / "factory"
    factory_root.mkdir(parents=True, exist_ok=True)
    factory = db.register_factory("f1", factory_root)
    write_factory_config(factory, {"name": "f1", "profiles": {}, "pipeline": {"max_auto_rounds": 1}})
    project = db.register_project("f1", "demo", repo_dir)
    write_project_file(project, {"slug": "demo", "checks": {"phase": [], "full": [], "required": []}})
    tdir = factory_root / "projects" / "demo" / "tasks" / task_id
    (tdir / "briefs").mkdir(parents=True, exist_ok=True)
    (tdir / "artifacts").mkdir(parents=True, exist_ok=True)

    plan_text = (
        "# Plan — Auth Check\n\n"
        "## Done\n\n"
        "1. Expired tokens are rejected — you check\n\n"
        "## Phase 1: Auth\n\n"
        "- Territory: src/\n"
        "- Waits: none\n"
    )
    (tdir / "plan.md").write_text(plan_text, encoding="utf-8")
    (tdir / "summary.md").write_text("# Summary\n\nAuth token expiry check.\n", encoding="utf-8")
    (tdir / "spec.md").write_text(
        "# Spec Delta\n\n## Why\nEnforce token expiry.\n\n## Spec\n+ auth#token-expiry\nAbout: Auth.\n"
        "Reject expired tokens.\nWhy: Security.\nDone: Expired token rejected.\n",
        encoding="utf-8",
    )

    req_list = list(required_checks or ["true"])
    run_cfg = {
        "tiers": {
            "primary": {"provider": "openai", "model": "gpt-primary"},
            "secondary": {"provider": "openai", "model": "gpt-secondary"},
        },
        "executors": {},
        "checks": {"phase": [], "full": req_list, "required": req_list},
        "runtime": {},
        "requirements": {},
        "verification": {},
        "finish": {"how": "ff-only", "target": "main"},
    }
    st = initial_task_state(
        task_id=task_id,
        folder=task_id,
        goal="Enforce auth token expiry",
        bug=False,
        branch=f"task/{task_id}",
        base=base_sha,
        worktree=str(repo_dir),
        run_config=run_cfg,
    )
    st["stage"] = "review"
    st["alloc"]["setup_done"] = True
    st["spec"]["status"] = "applied"
    st["spec"]["checked_digest"] = sha256_text((tdir / "spec.md").read_text(encoding="utf-8"))
    st["plan"]["status"] = "approved"
    st["plan"]["compiled_digest"] = sha256_text(plan_text)
    st["plan"]["phases"] = [
        {"n": 1, "title": "Auth", "territory": ["src/"], "waits": [], "grants": [], "status": "done"}
    ]
    st["plan"]["done_cases"] = [{"n": 1, "text": "Expired tokens are rejected", "manual": True}]
    st["plan"]["revision"] = compute_live_plan_revision(tdir, st, require_ready=False)
    st["plan"]["approved"] = {"by": "Owner", "words": "approved", "revision": st["plan"]["revision"]}
    st["review"]["cycles"] = [
        {
            "id": 1,
            "round": None,
            "head": tip_sha,
            "checks": [],
            "reviews": [],
            "findings": [],
            "results": [],
            "fixes": [],
            "at": "2026-01-01T00:00:00Z",
        }
    ]
    tref = db.insert_task(project, task_id=task_id, folder=task_id, task_dir=tdir, worktree=repo_dir, state=st)
    return tref, repo_dir, base_sha, tip_sha


def _args(tref: TaskRef, **kwargs: object) -> argparse.Namespace:
    base: dict[str, object] = {"id": tref.task_id, "project": tref.project.key, "factory": None}
    base.update(kwargs)
    return argparse.Namespace(**base)


def _record_clean_checks(tref: TaskRef, head: str, cmds: list[str] | None = None) -> None:
    for cmd in cmds or ["true"]:
        review_checks_record(
            _args(tref, cmd=cmd, exit_code=0, head=head, log=None)
        )


def _commit_change(repo_dir: Path, rel_path: str, content: str, msg: str) -> str:
    target = repo_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", rel_path)
    _git(repo_dir, "commit", "-m", msg)
    return head_sha(repo_dir)


class TestSeverityTiersAndMandatoryGuard(unittest.TestCase):
    def test_validate_reviewer_preserves_kinds_applies_default_severities_and_validates_explicit_tiers(self) -> None:
        parsed = validate_reviewer(
            {
                "summary": "Mixed findings across all four kinds.",
                "findings": [
                    {"kind": "defect", "where": "src/auth.py:10", "text": "Crash on empty token"},
                    {"kind": "convention", "where": "src/auth.py:1", "source": "AGENTS.md", "text": "Missing docstring"},
                    {"kind": "observation", "text": "Could simplify helper"},
                    {"kind": "unjudged", "text": "Confirm error message wording"},
                    {"kind": "defect", "severity": "critical", "where": "src/auth.py:20", "text": "Secret logged in plaintext"},
                    {"kind": "defect", "severity": "minor", "where": "src/auth.py:30", "text": "Log label typo"},
                ],
            },
            scope="delta",
        )
        self.assertEqual(tuple(FINDING_KINDS), ("defect", "convention", "observation", "unjudged"))
        self.assertEqual(tuple(FINDING_SEVERITIES), ("critical", "major", "minor", "improvement"))
        self.assertEqual(
            [(f["kind"], f["severity"]) for f in parsed["findings"]],
            [
                ("defect", "major"),
                ("convention", "major"),
                ("observation", "improvement"),
                ("unjudged", "minor"),
                ("defect", "critical"),
                ("defect", "minor"),
            ],
        )

        with self.assertRaises(StructuredValidationError):
            validate_reviewer(
                {
                    "summary": "Invalid tier.",
                    "findings": [{"kind": "defect", "severity": "blocker", "where": "a.py:1", "text": "Bad"}],
                },
                scope="delta",
            )

    def test_mandatory_failures_cannot_be_downgraded_to_improvement_or_minor(self) -> None:
        # 1) Missing coverage requirement downgraded to improvement -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_cov:
            validate_reviewer(
                {
                    "summary": "Missing done:1.",
                    "findings": [
                        {
                            "kind": "defect",
                            "severity": "improvement",
                            "where": "src/auth.py:1",
                            "source": "done:1",
                            "text": "Done #1 is not implemented.",
                        }
                    ],
                    "coverage": [{"req": "done:1", "status": "missing", "evidence": "Absent"}],
                },
                expected_reqs=["done:1"],
                scope="full",
            )
        self.assertIn("downgraded", str(ctx_cov.exception))

        # 2) Spec rule violation downgraded to minor -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_spec:
            validate_reviewer(
                {
                    "summary": "Spec broken.",
                    "findings": [
                        {
                            "kind": "defect",
                            "severity": "minor",
                            "where": "src/auth.py:12",
                            "source": "spec:auth#token-expiry",
                            "text": "Expired token is accepted.",
                        }
                    ],
                },
                scope="delta",
            )
        self.assertIn("downgraded", str(ctx_spec.exception))

        # 3) Failed required check downgraded to improvement -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_chk:
            validate_reviewer(
                {
                    "summary": "Check failed.",
                    "findings": [
                        {
                            "kind": "defect",
                            "severity": "improvement",
                            "where": "src/auth.py:5",
                            "source": "scripts/test",
                            "text": "Required check scripts/test failed with exit 1.",
                        }
                    ],
                },
                scope="delta",
                required_checks=["scripts/test"],
            )
        self.assertIn("downgraded", str(ctx_chk.exception))

    def test_mixed_findings_improvement_never_opens_fix_and_critical_major_block_pass_while_minor_can_defer_with_risk(
        self,
    ) -> None:
        old_env = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                tref, repo_dir, base_sha, tip_sha = _setup_review_task(Path(td), required_checks=["scripts/test"])
                _record_clean_checks(tref, tip_sha, ["scripts/test"])
                brief = review_brief(_args(tref)).data
                assign, rng = brief["assignment"], brief["range"]

                # CLI guard also rejects downgrading a broken spec rule to improvement.
                with self.assertRaises(RunweldError) as ctx_cli:
                    review_finding(
                        _args(
                            tref,
                            assignment=assign,
                            range=rng,
                            kind="defect",
                            severity="improvement",
                            where="src/auth.py:2",
                            source="spec:auth#token-expiry",
                            text="Expired token accepted.",
                            again=None,
                        )
                    )
                self.assertEqual(ctx_cli.exception.code, "invalid-severity-downgrade")

                # Record ONLY an improvement finding -> must NOT open Fix!
                review_finding(
                    _args(
                        tref,
                        assignment=assign,
                        range=rng,
                        kind="observation",
                        severity="improvement",
                        where="src/auth.py:1",
                        source=None,
                        text="Consider renaming helper variable for clarity.",
                        again=None,
                    )
                )
                review_complete(_args(tref, assignment=assign, range=rng, coverage_json=None))
                with self.assertRaises(RunweldError) as ctx_nofix:
                    review_fix_start(_args(tref))
                self.assertEqual(ctx_nofix.exception.code, "nothing-open")

                # Add a critical defect -> Judge pass MUST be refused even with --decide let-through!
                review_finding(
                    _args(
                        tref,
                        assignment=assign,
                        range=rng,
                        kind="defect",
                        severity="critical",
                        where="src/auth.py:2",
                        source=None,
                        text="Plaintext secret token is written to debug output.",
                        again=None,
                    )
                )
                with self.assertRaises(RunweldError) as ctx_block:
                    judge_verdict(
                        _args(
                            tref,
                            report="Trying to wave through critical finding",
                            predicted="pass",
                            retro="no",
                            engine="openai",
                            decide=[["D1", "let-through", "ignore for now"]],
                            changes_json='[{"behavior": "Token check added", "plan_ref": "Phase 1"}]',
                        ),
                        kind="pass",
                    )
                self.assertEqual(ctx_block.exception.code, "blocking-severity")

                # Now start a fresh task with ONLY a non-mandatory minor finding -> requires decision, can defer with recorded risk in guide!
                tref2, repo2, _b2, tip2 = _setup_review_task(Path(td) / "t2", task_id="t-minor")
                _record_clean_checks(tref2, tip2)
                b2 = review_brief(_args(tref2)).data
                review_finding(
                    _args(
                        tref2,
                        assignment=b2["assignment"],
                        range=b2["range"],
                        kind="defect",
                        severity="minor",
                        where="src/auth.py:2",
                        source=None,
                        text="Minor formatting discrepancy in warning log prefix.",
                        again=None,
                    )
                )
                review_complete(_args(tref2, assignment=b2["assignment"], range=b2["range"], coverage_json=None))

                # Cannot pass without deciding the minor finding (cannot be silently dropped).
                with self.assertRaises(RunweldError) as ctx_undecided:
                    judge_verdict(
                        _args(
                            tref2,
                            report="Pass without deciding minor item",
                            predicted="pass",
                            retro="no",
                            engine="openai",
                            decide=[],
                            changes_json='[{"behavior": "Token check added", "plan_ref": "Phase 1"}]',
                        ),
                        kind="pass",
                    )
                self.assertEqual(ctx_undecided.exception.code, "undecided-items")

                # Explicit let-through with recorded risk passes and surfaces in guide.md!
                verdict_res = judge_verdict(
                    _args(
                        tref2,
                        report="Minor log formatting deferred with low risk",
                        predicted="pass",
                        retro="no",
                        engine="openai",
                        decide=[["D1", "let-through", "Cosmetic log prefix risk accepted for follow-up"]],
                        changes_json='[{"behavior": "Token check added", "plan_ref": "Phase 1"}]',
                    ),
                    kind="pass",
                )
                self.assertEqual(verdict_res.data["dispositions"][0]["action"], "let-through")
                self.assertIn("Cosmetic log prefix risk", verdict_res.data["dispositions"][0]["reason"])

                backup = judge_land_backup(_args(tref2)).data
                judge_land_record(_args(tref2, head=tip2, summary=None, backup=backup["branch"]))
                judge_land_verify(_args(tref2))
                page = human_gate_page_write(
                    _args(tref2, guide="# Review Guide\n\nCheck token expiry.", guide_file=None, message=None)
                ).data
                self.assertIn("## Deferred minor findings & recorded risks", page["guide"])
                self.assertIn("Cosmetic log prefix risk accepted for follow-up", page["guide"])
        finally:
            if old_env is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_env


class TestRecurrenceMatchingDedupeAndAreaChurn(unittest.TestCase):
    def test_rephrased_recurrence_injects_history_on_2nd_and_stops_fix_enforcing_question_on_3rd(self) -> None:
        old_env = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                tref, repo_dir, _base_sha, head1 = _setup_review_task(Path(td), task_id="t-rec")
                _record_clean_checks(tref, head1)
                b1 = review_brief(_args(tref)).data

                # 1st occurrence (with an in-pass duplicate to confirm single-pass dedupe!)
                review_finding(
                    _args(
                        tref,
                        assignment=b1["assignment"],
                        range=b1["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source="spec:auth#token-expiry",
                        text="Expired tokens are accepted when clock skew is zero.",
                        again=None,
                    )
                )
                review_finding(
                    _args(
                        tref,
                        assignment=b1["assignment"],
                        range=b1["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source="spec:auth#token-expiry",
                        text="Zero clock skew still allows an expired token to be accepted.",
                        again=None,
                    )
                )
                review_complete(_args(tref, assignment=b1["assignment"], range=b1["range"], coverage_json=None))

                st1 = load_state(tref)
                hist1 = analyze_defect_history(st1)
                # Duplicate in the same pass MUST NOT inflate recurrence count!
                self.assertEqual(hist1["max_occurrences"], 1)
                self.assertFalse(hist1["stop_local_fix"])
                open1 = open_defects_and_failures(st1, st1["review"]["cycles"][-1], head1, for_fix=True)
                self.assertEqual(len(open1), 1)
                self.assertEqual(open1[0]["duplicate_ids"], ["D2"])

                # Recheck on same HEAD via evidence-owed (NO intervening fix!) -> MUST NOT inflate recurrence!
                judge_verdict(
                    _args(tref, owed="reviewer", reviewer_scope=None, case=[], decide=[], report="Re-check same HEAD"),
                    kind="evidence-owed",
                )
                b1_re = review_brief(_args(tref)).data
                review_finding(
                    _args(
                        tref,
                        assignment=b1_re["assignment"],
                        range=b1_re["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source="spec:auth#token-expiry",
                        text="Expired token validation still passes at zero clock skew.",
                        again=None,
                    )
                )
                review_complete(_args(tref, assignment=b1_re["assignment"], range=b1_re["range"], coverage_json=None))
                hist_re = analyze_defect_history(load_state(tref))
                self.assertEqual(hist_re["max_occurrences"], 1)
                self.assertEqual(hist_re["open_by_id"]["D1"]["failed_fixes"], 0)

                # Clear pending evidence-owed by starting a fresh clean task to drive full Fix 1 -> Fix 2 -> Escalation
                tref_f, repo_f, _bf, f_h1 = _setup_review_task(Path(td) / "flow", task_id="t-rec-flow")
                _record_clean_checks(tref_f, f_h1)
                fb1 = review_brief(_args(tref_f)).data
                review_finding(
                    _args(
                        tref_f,
                        assignment=fb1["assignment"],
                        range=fb1["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source="spec:auth#token-expiry",
                        text="Expired tokens are accepted when clock skew is zero.",
                        again=None,
                    )
                )
                review_complete(_args(tref_f, assignment=fb1["assignment"], range=fb1["range"], coverage_json=None))

                # 1st occurrence -> normal Fix 1
                review_fix_start(_args(tref_f))
                f_h2 = _commit_change(repo_f, "src/auth.py", "def check_token(exp=0):\n    return exp >= 0  # try 1\n", "fix: try 1")
                review_fix_report(_args(tref_f, became="Adjusted comparison operator", commit=[f_h2]))
                review_fix_done(_args(tref_f))

                # Delta review after Fix 1: rephrased wording, NO --again -> recognized as 2nd occurrence!
                _record_clean_checks(tref_f, f_h2)
                fb2 = review_brief(_args(tref_f)).data
                self.assertEqual(fb2["scope"], "delta")
                review_finding(
                    _args(
                        tref_f,
                        assignment=fb2["assignment"],
                        range=fb2["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source="auth#token-expiry",
                        text="Zero clock skew still allows an expired token to pass validation.",
                        again=None,
                    )
                )
                review_complete(_args(tref_f, assignment=fb2["assignment"], range=fb2["range"], coverage_json=None))

                hist2 = analyze_defect_history(load_state(tref_f))
                self.assertEqual(hist2["max_occurrences"], 2)
                self.assertFalse(hist2["same_area_churn"])
                self.assertFalse(hist2["stop_local_fix"])

                # 2nd occurrence -> Fix 2 brief MUST contain prior failure history + root-cause & adjacent-case requirements!
                review_fix_start(_args(tref_f))
                fix2_brief_data = review_fix_brief(_args(tref_f)).data
                fix2_brief_text = Path(fix2_brief_data["brief"]).read_text(encoding="utf-8")
                self.assertIn("Root-cause analysis required", fix2_brief_text)
                self.assertIn("Adjacent-case check required", fix2_brief_text)
                self.assertIn("Adjusted comparison operator", fix2_brief_text)

                f_h3 = _commit_change(repo_f, "src/auth.py", "def check_token(exp=0):\n    return exp >= 0  # try 2\n", "fix: try 2")
                review_fix_report(_args(tref_f, became="Tweaked boundary guard", commit=[f_h3]))
                review_fix_done(_args(tref_f))

                # Delta review after Fix 2: rephrased 3rd occurrence, NO --again -> stops blind Fix & enforces Judge question!
                _record_clean_checks(tref_f, f_h3)
                fb3 = review_brief(_args(tref_f)).data
                review_finding(
                    _args(
                        tref_f,
                        assignment=fb3["assignment"],
                        range=fb3["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source="spec:auth#token-expiry",
                        text="Token validation does not reject expired credentials at zero skew.",
                        again=None,
                    )
                )
                review_complete(_args(tref_f, assignment=fb3["assignment"], range=fb3["range"], coverage_json=None))

                hist3 = analyze_defect_history(load_state(tref_f))
                self.assertEqual(hist3["max_occurrences"], 3)
                self.assertTrue(hist3["stop_local_fix"])
                self.assertTrue(hist3["requires_human_escalation"])

                with self.assertRaises(RunweldError) as ctx_stop:
                    review_fix_start(_args(tref_f))
                self.assertEqual(ctx_stop.exception.code, "anti-churn-escalate")

                # Judge brief surfaces recurrence history and escalation requirement.
                jb = judge_brief(_args(tref_f)).data
                self.assertTrue(jb["requires_human_escalation"])
                jb_text = Path(jb["brief"]).read_text(encoding="utf-8")
                self.assertIn("ESCALATION REQUIRED", jb_text)

                # Judge attempting another blind `round` on 3rd occurrence MUST be refused!
                with self.assertRaises(RunweldError) as ctx_esc:
                    judge_verdict(
                        _args(
                            tref_f,
                            report="Try one more round",
                            predicted="round",
                            engine="openai",
                            decide=[["D3", "round", "Try fixing again"]],
                            note=[["Fix token expiry again", "bug"]],
                            changes_json=None,
                            question=None,
                        ),
                        kind="round",
                    )
                self.assertEqual(ctx_esc.exception.code, "recurrence-escalation-required")

                # Judge escalating via `question` succeeds with structured disposition!
                q_res = judge_verdict(
                    _args(
                        tref_f,
                        report="Two local fixes failed; proposing redesigned clock abstraction",
                        predicted="round",
                        engine="openai",
                        decide=[["D3", "escalate", "Repeated recurrence requires owner design decision"]],
                        question="Should we switch token expiry to an explicit monotonic clock helper?",
                        changes_json=None,
                    ),
                    kind="question",
                )
                self.assertEqual(q_res.data["kind"], "question")
                self.assertEqual(q_res.data["dispositions"][0]["action"], "escalate")

                # Once owner answers, Judge is allowed to proceed with the owner's chosen direction.
                record_judge_answer(tref_f, "Yes, adopt the monotonic clock helper in one clean round.")
                r_after = judge_verdict(
                    _args(
                        tref_f,
                        report="Applying owner-approved clock helper design",
                        predicted=None,
                        engine=None,
                        decide=[["D3", "round", "Owner approved redesigned monotonic clock helper"]],
                        note=[["Implement monotonic clock helper for token expiry", "bug"]],
                        changes_json=None,
                        question=None,
                    ),
                    kind="round",
                )
                self.assertEqual(r_after.data["kind"], "round")
        finally:
            if old_env is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_env

    def test_distinct_defects_in_same_file_not_conflated_yet_post_fix_regression_triggers_area_churn_and_full_review_override(
        self,
    ) -> None:
        old_env = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                tref, repo_dir, base_sha, head1 = _setup_review_task(Path(td), task_id="t-churn")
                _record_clean_checks(tref, head1)
                b1 = review_brief(_args(tref)).data

                # Two genuinely distinct defects in the SAME file on initial review -> NOT conflated, NO churn yet.
                review_finding(
                    _args(
                        tref,
                        assignment=b1["assignment"],
                        range=b1["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:2",
                        source=None,
                        text="Search query matching is case-sensitive and drops uppercase titles.",
                        again=None,
                    )
                )
                review_finding(
                    _args(
                        tref,
                        assignment=b1["assignment"],
                        range=b1["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:40",
                        source=None,
                        text="Pagination offset divides by zero when page size is zero.",
                        again=None,
                    )
                )
                review_complete(_args(tref, assignment=b1["assignment"], range=b1["range"], coverage_json=None))

                hist_init = analyze_defect_history(load_state(tref))
                self.assertEqual(len(hist_init["groups"]), 2)
                self.assertEqual(hist_init["max_occurrences"], 1)
                self.assertFalse(hist_init["same_area_churn"])

                # Fix 1 modifies src/auth.py
                review_fix_start(_args(tref))
                head2 = _commit_change(
                    repo_dir,
                    "src/auth.py",
                    "def check_token(exp=0):\n    return exp > 0\n",
                    "fix: update auth.py",
                )
                review_fix_report(_args(tref, became="Fixed case sensitivity and pagination", commit=[head2]))
                review_fix_done(_args(tref))

                # Post-fix Delta review reports a NEW distinct blocking defect in src/auth.py!
                _record_clean_checks(tref, head2)
                b2 = review_brief(_args(tref)).data
                self.assertEqual(b2["scope"], "delta")
                review_finding(
                    _args(
                        tref,
                        assignment=b2["assignment"],
                        range=b2["range"],
                        kind="defect",
                        severity="major",
                        where="src/auth.py:15",
                        source=None,
                        text="Refresh token rotation throws KeyError when session cache is empty.",
                        again=None,
                    )
                )
                review_complete(_args(tref, assignment=b2["assignment"], range=b2["range"], coverage_json=None))

                hist_churn = analyze_defect_history(load_state(tref))
                # Distinct defect: 3 separate groups, occurrences == 1 (NOT conflated with earlier defects!)
                self.assertEqual(len(hist_churn["groups"]), 3)
                self.assertEqual(hist_churn["open_by_id"]["D3"]["occurrences"], 1)
                # YET same-area churn IS detected and stops blind local Fix immediately!
                self.assertTrue(hist_churn["same_area_churn"])
                self.assertTrue(hist_churn["stop_local_fix"])
                self.assertEqual(hist_churn["area_churn"][0]["area"], "src/auth.py")
                self.assertEqual(hist_churn["area_churn"][0]["reason"], "new_defect_in_fixed_area")

                with self.assertRaises(RunweldError) as ctx_churn:
                    review_fix_start(_args(tref))
                self.assertEqual(ctx_churn.exception.code, "anti-churn-escalate")

                # Judge issues `evidence-owed` with `reviewer_scope="full"` -> forces Full review from task base using Primary!
                ev = judge_verdict(
                    _args(
                        tref,
                        owed="reviewer",
                        reviewer_scope="full",
                        case=[],
                        decide=[],
                        report="Local fix destabilized src/auth.py; run Full review from base",
                    ),
                    kind="evidence-owed",
                )
                self.assertEqual(ev.data["reviewer_scope"], "full")
                self.assertEqual(ev.data["dispositions"][0]["action"], "full-review")

                forced_brief = review_brief(_args(tref)).data
                self.assertEqual(forced_brief["scope"], "full")
                self.assertEqual(forced_brief["range"], f"{base_sha}..{head2}")
                self.assertEqual(forced_brief["executor"]["model"], "gpt-primary")
                self.assertIn("done:1", forced_brief["expected_reqs"])
        finally:
            if old_env is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_env

    def test_validate_judge_enforces_reviewer_scope_and_blocking_and_escalation_contracts(self) -> None:
        # reviewer_scope="full" accepted for owed="reviewer"
        ok_ev = validate_judge(
            {
                "verdict": "evidence-owed",
                "report": "Need full review from base due to area churn.",
                "owed": "reviewer",
                "reviewer_scope": "full",
            },
            is_first=True,
            open_item_ids=["D3"],
        )
        self.assertEqual(ok_ev["reviewer_scope"], "full")

        # reviewer_scope rejected when owed="verify"
        with self.assertRaises(StructuredValidationError):
            validate_judge(
                {
                    "verdict": "evidence-owed",
                    "report": "Re-verify.",
                    "owed": "verify",
                    "reviewer_scope": "full",
                },
                is_first=True,
                open_item_ids=[],
            )

        # pass rejected when blocking_item_ids is non-empty
        with self.assertRaises(StructuredValidationError):
            validate_judge(
                {
                    "verdict": "pass",
                    "report": "Looks ok",
                    "predicted": "pass",
                    "retro": "no",
                    "decisions": [{"id": "D1", "action": "let-through", "reason": "wave through"}],
                    "changes": [{"behavior": "Updated auth", "plan_ref": "Phase 1"}],
                },
                is_first=True,
                open_item_ids=["D1"],
                blocking_item_ids=["D1"],
            )

        # round rejected when require_human_escalation is True
        with self.assertRaises(StructuredValidationError):
            validate_judge(
                {
                    "verdict": "round",
                    "report": "Try again",
                    "predicted": "round",
                    "decisions": [{"id": "D3", "action": "round", "reason": "Try again"}],
                    "notes": [{"text": "Fix auth", "cause": "bug"}],
                },
                is_first=True,
                open_item_ids=["D3"],
                blocking_item_ids=["D3"],
                require_human_escalation=True,
            )


if __name__ == "__main__":
    unittest.main()
