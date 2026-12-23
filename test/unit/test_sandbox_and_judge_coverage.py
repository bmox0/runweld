"""Unit tests for reviewer/judge workspace-write sandbox hardening and soft Judge diff coverage checks."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runweld.core.models import FactoryRef, ProjectRef, TaskRef
from runweld.engine.stages.judge import JudgeStageMixin
from runweld.engine.stages.review import ReviewStageMixin
from runweld.runners.base import RunRequest, RunResult
from runweld.runners.codex import codex_args
from runweld.state import db
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.workflow.human_gate import human_gate_page_write
from runweld.workflow.judge import (
    find_uncovered_diff_files,
    format_uncovered_diff_advisory,
    judge_land_backup,
    judge_land_record,
    judge_land_verify,
    judge_verdict,
)


def _git(repo: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
    }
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


def _init_git_repo(root: Path, initial_files: dict[str, str] | None = None) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    files = initial_files or {"README.md": "# Demo\n", "src/app.py": "def greet():\n    return 'hi'\n"}
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return _git(root, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class _StubReviewHarness(ReviewStageMixin):
    def __init__(self, captured: dict[str, object]) -> None:
        self.captured = captured
        self.registry = None
        self._last_errors: dict[str, str] = {}

    def _runner_env(self, task_ref: TaskRef, st: dict[str, object]) -> dict[str, str]:
        return {}

    async def _run_structured_attempt(self, task_ref, st, **kwargs):
        self.captured.update(kwargs)
        return (
            {"id": 1, "provider": "codex"},
            RunResult(ok=False, stopped=True, error="stopped-for-inspection"),
            None,
        )


class _StubJudgeHarness(JudgeStageMixin):
    def __init__(self, captured: dict[str, object]) -> None:
        self.captured = captured
        self.registry = None
        self._last_errors: dict[str, str] = {}

    def _runner_env(self, task_ref: TaskRef, st: dict[str, object]) -> dict[str, str]:
        return {}

    async def _run_structured_attempt(self, task_ref, st, **kwargs):
        self.captured.update(kwargs)
        return (
            {"id": 1, "provider": "codex"},
            RunResult(ok=False, stopped=True, error="stopped-for-inspection"),
            None,
        )


def _make_stub_task_ref(tmp: Path, repo: Path) -> TaskRef:
    froot = tmp / "factory"
    froot.mkdir(parents=True, exist_ok=True)
    tdir = froot / "projects" / "demo" / "tasks" / "t1"
    (tdir / "briefs").mkdir(parents=True, exist_ok=True)
    (tdir / "artifacts").mkdir(parents=True, exist_ok=True)
    (tdir / "spec.md").write_text("# Spec\n", encoding="utf-8")
    (tdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    fref = FactoryRef(name="work", root=froot)
    pref = ProjectRef(id=1, factory=fref, slug="demo", checkout=repo)
    return TaskRef(pk=1, project=pref, task_id="t1", folder="t1", task_dir=tdir, worktree=repo)


class TestSandboxHardening(unittest.TestCase):
    def test_codex_args_renders_workspace_write_for_reviewer_and_judge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            tdir = root / "task"
            tmp_dir = tempfile.gettempdir()
            req = RunRequest(
                prompt="Inspect diff",
                cwd=root,
                read_only=False,
                full_access=False,
                add_dirs=[str(tdir), tmp_dir],
            )
            argv = codex_args(req, last_file=root / "last.txt", effort="high")
            self.assertIn("-s", argv)
            self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
            self.assertNotIn("danger-full-access", argv)
            self.assertIn("sandbox_workspace_write.network_access=true", argv)
            self.assertIn(
                f"sandbox_workspace_write.writable_roots={json.dumps([str(tdir), tmp_dir])}",
                argv,
            )

    def test_reviewer_uses_workspace_write_and_keeps_tracked_immutability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            repo = tmp / "repo"
            base = _init_git_repo(repo)
            head = _commit_files(repo, {"src/app.py": "def greet():\n    return 'hello'\n"}, "feat: greet")
            task_ref = _make_stub_task_ref(tmp, repo)
            st = {
                "id": "t1",
                "branch": "main",
                "base": base,
                "worktree": str(repo),
                "run": {
                    "checks": {"full": [], "required": []},
                    "executors": {
                        "reviewer_full": {"provider": "codex", "model": "gpt-5", "effort": "high"},
                        "reviewer_delta": {"provider": "codex", "model": "gpt-5-mini", "effort": "medium"},
                    },
                },
                "plan": {"phases": [{"n": 1, "title": "P1"}], "done_cases": []},
                "review": {
                    "cycles": [
                        {"id": 1, "round": None, "head": head, "checks": [], "reviews": [], "findings": [], "results": [], "fixes": []}
                    ]
                },
                "judge": {"verdicts": [], "pending_question": None},
            }

            captured: dict[str, object] = {}
            harness = _StubReviewHarness(captured)
            with patch("runweld.engine.stages.review.load_project_knowledge", return_value={}):
                outcome = asyncio.run(harness._drive_review_step(task_ref, st, asyncio.Event()))

            self.assertEqual(outcome, "stopped")
            self.assertEqual(captured["role"], "reviewer")
            self.assertIs(captured["read_only"], False)
            self.assertIs(captured["full_access"], False)
            extra_dirs = captured.get("extra_add_dirs")
            self.assertIsInstance(extra_dirs, list)
            self.assertIn(tempfile.gettempdir(), extra_dirs)

            # Verify CodexRunner args rendered for this configuration use workspace-write.
            req = RunRequest(
                prompt=str(captured["prompt"]),
                cwd=repo,
                read_only=bool(captured["read_only"]),
                full_access=bool(captured["full_access"]),
                add_dirs=[str(task_ref.task_dir), *extra_dirs],
            )
            argv = codex_args(req, last_file=tmp / "last.txt", effort=None)
            self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
            self.assertNotIn("danger-full-access", argv)

            # Verify tracked_worktree_fingerprint defense-in-depth post_check remains intact:
            # untracked diagnostic file is permitted, tracked file edit is rejected.
            post_check = captured["post_check"]
            assert callable(post_check)
            (repo / ".diag.tmp").write_text("diagnostic\n", encoding="utf-8")
            self.assertEqual(post_check({"summary": "ok", "findings": []}, head, head), [])

            (repo / "src" / "app.py").write_text("hijacked\n", encoding="utf-8")
            errs = post_check({"summary": "ok", "findings": []}, head, head)
            self.assertTrue(any("must not modify tracked repository files" in e for e in errs), errs)

    def test_judge_uses_workspace_write_and_keeps_tracked_immutability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            repo = tmp / "repo"
            base = _init_git_repo(repo)
            head = _commit_files(repo, {"src/app.py": "def greet():\n    return 'hello'\n"}, "feat: greet")
            task_ref = _make_stub_task_ref(tmp, repo)
            st = {
                "id": "t1",
                "branch": "main",
                "base": base,
                "worktree": str(repo),
                "run": {
                    "checks": {"full": [], "required": []},
                    "executors": {
                        "judge": {"provider": "codex", "model": "gpt-5", "effort": "high"},
                    },
                },
                "plan": {"phases": [{"n": 1, "title": "P1"}], "done_cases": []},
                "review": {
                    "cycles": [
                        {"id": 1, "round": None, "head": head, "checks": [], "reviews": [], "findings": [], "results": [], "fixes": []}
                    ]
                },
                "judge": {"verdicts": [], "pending_question": None},
            }

            captured: dict[str, object] = {}
            harness = _StubJudgeHarness(captured)
            with (
                patch("runweld.engine.stages.judge.load_project_knowledge", return_value={}),
                patch("runweld.engine.stages.judge.db.list_attempts", return_value=[]),
            ):
                outcome = asyncio.run(harness._drive_judge_step(task_ref, st, asyncio.Event()))

            self.assertEqual(outcome, "stopped")
            self.assertEqual(captured["role"], "judge")
            self.assertIs(captured["read_only"], False)
            self.assertIs(captured["full_access"], False)
            extra_dirs = captured.get("extra_add_dirs")
            self.assertIsInstance(extra_dirs, list)
            self.assertIn(tempfile.gettempdir(), extra_dirs)

            req = RunRequest(
                prompt=str(captured["prompt"]),
                cwd=repo,
                read_only=bool(captured["read_only"]),
                full_access=bool(captured["full_access"]),
                add_dirs=[str(task_ref.task_dir), *extra_dirs],
            )
            argv = codex_args(req, last_file=tmp / "last.txt", effort=None)
            self.assertEqual(argv[argv.index("-s") + 1], "workspace-write")
            self.assertNotIn("danger-full-access", argv)

            post_check = captured["post_check"]
            assert callable(post_check)
            (repo / ".judge-diag.tmp").write_text("ok\n", encoding="utf-8")
            self.assertEqual(
                post_check(
                    {"verdict": "pass", "changes": [{"behavior": "Updated src/app.py", "plan_ref": "Phase 1"}]},
                    head,
                    head,
                ),
                [],
            )

            (repo / "src" / "app.py").write_text("mutated\n", encoding="utf-8")
            errs = post_check(
                {"verdict": "pass", "changes": [{"behavior": "Updated src/app.py", "plan_ref": "Phase 1"}]},
                head,
                head,
            )
            self.assertTrue(any("must not modify tracked repository files" in e for e in errs), errs)


class TestFindUncoveredDiffFiles(unittest.TestCase):
    def test_all_changed_files_cited_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            base = _init_git_repo(repo)
            head = _commit_files(
                repo,
                {
                    "src/app.py": "def greet():\n    return 'hello'\n",
                    "src/util.py": "VALUE = 1\n",
                    "docs/guide.md": "# Guide\n",
                },
                "feat: update app, util, guide",
            )
            changes = [
                {"behavior": "Updated greeting in `src/app.py`", "plan_ref": "Phase 1"},
                {"behavior": "Added helper constant", "files": ["src/util.py"], "plan_ref": "Phase 1"},
                {"change": "Documented behavior", "path": "docs/guide.md"},
            ]
            self.assertEqual(find_uncovered_diff_files(changes, base=base, head=head, tree=repo), [])

    def test_extra_modified_file_omitted_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            base = _init_git_repo(repo)
            head = _commit_files(
                repo,
                {
                    "src/app.py": "def greet():\n    return 'hello'\n",
                    "src/unmentioned.py": "SECRET_FLAG = True\n",
                },
                "feat: greet + extra file",
            )
            changes = [{"behavior": "Updated greet() in src/app.py", "plan_ref": "Phase 1"}]
            self.assertEqual(
                find_uncovered_diff_files(changes, base=base, head=head, tree=repo),
                ["src/unmentioned.py"],
            )

    def test_subpath_and_filename_matching_without_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            base = _init_git_repo(repo)
            head = _commit_files(
                repo,
                {
                    "src/workflow/judge.py": "# workflow judge\n",
                    "src/stages/judge.py": "# stage judge\n",
                    "src/app.py": "X = 1\n",
                    "src/my_app.py": "Y = 2\n",
                    "scripts/test": "#!/bin/sh\nexit 0\n",
                    "docs/readme.md": "# Docs\n",
                    "Makefile": "all:\n\t@true\n",
                },
                "feat: multi-file diff",
            )
            changes = [
                # Subpath workflow/judge.py covers src/workflow/judge.py ONLY (not src/stages/judge.py).
                {"behavior": "Added coverage helper in workflow/judge.py:10-20", "plan_ref": "Phase 1"},
                # Bare filename app.py (with possessive) covers src/app.py ONLY (not src/my_app.py).
                {"behavior": "Adjusted app.py's greeting and Makefile target", "plan_ref": "Phase 1"},
                # Plain prose words 'test' and 'docs' must NOT falsely match scripts/test or docs/readme.md.
                {"behavior": "Ran test suite and verified docs behavior", "plan_ref": "Phase 1"},
            ]
            self.assertEqual(
                find_uncovered_diff_files(changes, base=base, head=head, tree=repo),
                ["docs/readme.md", "scripts/test", "src/my_app.py", "src/stages/judge.py"],
            )

            # Explicit directory token `docs/` and exact path `scripts/test` in summary cover those two.
            changes.append({"summary": "Updated docs/ and scripts/test"})
            self.assertEqual(
                find_uncovered_diff_files(changes, base=base, head=head, tree=repo),
                ["src/my_app.py", "src/stages/judge.py"],
            )

    def test_conflicting_directory_prefix_does_not_cover_other_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            base = _init_git_repo(repo)
            head = _commit_files(repo, {"src/app.py": "X = 2\n"}, "feat: edit src/app.py")
            changes = [{"behavior": "Updated other/app.py behavior", "plan_ref": "Phase 1"}]
            self.assertEqual(
                find_uncovered_diff_files(changes, base=base, head=head, tree=repo),
                ["src/app.py"],
            )

    def test_clean_diff_and_edge_inputs_return_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "repo"
            base = _init_git_repo(repo)
            self.assertEqual(find_uncovered_diff_files([], base=base, head=base, tree=repo), [])
            self.assertEqual(find_uncovered_diff_files([], base="", head=base, tree=repo), [])
            self.assertEqual(find_uncovered_diff_files([], base=base, head=base, tree=repo / "missing"), [])

    def test_format_uncovered_diff_advisory_empty_and_capped(self) -> None:
        self.assertIsNone(format_uncovered_diff_advisory([]))
        short = format_uncovered_diff_advisory(["src/a.py", "src/b.py"])
        assert short is not None
        self.assertIn("`src/a.py`", short)
        self.assertIn("`src/b.py`", short)
        self.assertNotIn("more)", short)

        many = [f"src/f{i:02d}.py" for i in range(13)]
        capped = format_uncovered_diff_advisory(many, limit=10)
        assert capped is not None
        self.assertIn("13 modified file(s)", capped)
        self.assertIn("`src/f00.py`", capped)
        self.assertIn("`src/f09.py`", capped)
        self.assertNotIn("`src/f10.py`", capped)
        self.assertIn("(+3 more)", capped)


class TestJudgeVerdictSoftCoverageAdvisory(unittest.TestCase):
    def _setup_ready_task(
        self,
        tmp: Path,
        task_id: str,
        changed_files: dict[str, str],
    ) -> tuple[Path, TaskRef]:
        repo = tmp / f"repo-{task_id}"
        base = _init_git_repo(repo)
        _git(repo, "checkout", "-b", f"task/{task_id}")
        head = _commit_files(repo, changed_files, "feat: task changes")

        sdir = tmp / "state"
        sdir.mkdir(parents=True, exist_ok=True)
        prev_sdir = os.environ.get("RUNWELD_STATE_DIR")
        os.environ["RUNWELD_STATE_DIR"] = str(sdir)
        self.addCleanup(
            lambda: os.environ.__setitem__("RUNWELD_STATE_DIR", prev_sdir)
            if prev_sdir is not None
            else os.environ.pop("RUNWELD_STATE_DIR", None)
        )

        froot = tmp / "factory"
        froot.mkdir(parents=True, exist_ok=True)
        (froot / "factory.toml").write_text("version = 1\n", encoding="utf-8")
        fref = db.get_factory("work") or db.register_factory("work", froot)
        proj_slug = f"proj-{task_id}"
        pref = db.get_project_by_key(fref.name, proj_slug) or db.register_project(
            fref.name, proj_slug, repo
        )
        pref.project_dir.mkdir(parents=True, exist_ok=True)
        pref.config_path.write_text("version = 1\n", encoding="utf-8")
        tdir = froot / "projects" / pref.slug / "tasks" / task_id
        (tdir / "briefs").mkdir(parents=True, exist_ok=True)
        (tdir / "artifacts").mkdir(parents=True, exist_ok=True)
        (tdir / "spec.md").write_text("# Spec\n", encoding="utf-8")
        (tdir / "plan.md").write_text("# Plan\n\n## Phases\n\n### Phase 1: Update\n", encoding="utf-8")

        state = {
            "schema_version": db.SCHEMA_VERSION,
            "id": task_id,
            "goal": "Test judge diff coverage advisory",
            "status": "active",
            "stage": "review",
            "branch": f"task/{task_id}",
            "base": base,
            "worktree": str(repo),
            "run": {
                "checks": {"full": ["true"], "required": ["true"]},
                "finish": {"how": "ff-only", "target": "main"},
                "executors": {"judge": {"provider": "codex", "model": "gpt-5", "effort": "high"}},
            },
            "plan": {
                "phases": [{"n": 1, "title": "Update", "territory": ["src/app.py"]}],
                "done_cases": [{"n": 1, "text": "Manual check", "manual": True}],
            },
            "rounds": [],
            "notes": [],
            "decisions": [],
            "review": {
                "cycles": [
                    {
                        "id": 1,
                        "round": None,
                        "head": head,
                        "checks": [{"cmd": "true", "head": head, "exit_code": 0, "at": "2026-01-01T00:00:00Z"}],
                        "reviews": [
                            {
                                "assignment": "cycle-1-initial",
                                "range": f"{base}..{head}",
                                "head": head,
                                "role": "reviewer",
                                "at": "2026-01-01T00:00:00Z",
                            }
                        ],
                        "findings": [],
                        "results": [],
                        "fixes": [],
                    }
                ]
            },
            "judge": {
                "verdicts": [],
                "pending_question": None,
                "judge_rounds_streak": 0,
                "land": {"backups": [], "recorded": None, "verified": None},
            },
            "human_gate": {"page": None, "acceptance": None},
            "history": [],
        }
        task_ref = db.insert_task(
            pref,
            task_id=task_id,
            folder=task_id,
            task_dir=tdir,
            worktree=repo,
            state=state,
        )
        with mutate_state(task_ref) as st:
            st["stage"] = "review"
        return repo, resolve_task_ref(cwd=repo, task_id=task_id)

    def test_pass_verdict_with_uncovered_files_remains_pass_and_surfaces_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            repo, task_ref = self._setup_ready_task(
                tmp,
                "cov-adv",
                {
                    "src/app.py": "def greet():\n    return 'hello'\n",
                    "src/extra.py": "EXTRA = 42\n",
                },
            )
            args = argparse.Namespace(
                id="cov-adv",
                factory="work",
                project="proj-cov-adv",
                report="Looks solid.",
                predicted="pass",
                engine="codex",
                retro="no",
                retro_reason=None,
                decide=[],
                changes_json=json.dumps(
                    [{"behavior": "Updated greet() in src/app.py", "plan_ref": "Phase 1"}]
                ),
                evidence_note=None,
                note=None,
                question=None,
            )
            res = judge_verdict(args, kind="pass")
            verdict = res.data
            # NEVER downgraded or rejected!
            self.assertEqual(verdict["kind"], "pass")
            self.assertEqual(verdict["uncovered_diff_files"], ["src/extra.py"])
            self.assertEqual(len(verdict["advisory_notes"]), 1)
            self.assertIn("`src/extra.py`", verdict["advisory_notes"][0])
            self.assertTrue(any("`src/extra.py`" in line for line in res.lines), res.lines)

            st = load_state(task_ref)
            self.assertEqual(st["judge"]["verdicts"][-1]["kind"], "pass")
            self.assertEqual(st["notes"], [])

            # Land and write human-gate page -> advisory surfaces cleanly and idempotently.
            head = _git(repo, "rev-parse", "HEAD")
            judge_land_backup(argparse.Namespace(id="cov-adv", factory="work", project="proj-cov-adv"))
            judge_land_record(
                argparse.Namespace(
                    id="cov-adv", factory="work", project="proj-cov-adv", backup=None, head=head, summary=None
                )
            )
            judge_land_verify(argparse.Namespace(id="cov-adv", factory="work", project="proj-cov-adv"))
            human_gate_page_write(
                argparse.Namespace(
                    id="cov-adv",
                    factory="work",
                    project="proj-cov-adv",
                    guide="# Review Guide\n\nCheck greet().",
                    guide_file=None,
                    message=None,
                )
            )
            guide_path = task_ref.task_dir / "guide.md"
            guide_text = guide_path.read_text(encoding="utf-8")
            self.assertIn("## Judge diff coverage advisory", guide_text)
            self.assertIn("`src/extra.py`", guide_text)

            # Re-writing from guide.md must be idempotent (no duplicate advisory section).
            human_gate_page_write(
                argparse.Namespace(
                    id="cov-adv",
                    factory="work",
                    project="proj-cov-adv",
                    guide=None,
                    guide_file=str(guide_path),
                    message=None,
                )
            )
            guide_again = guide_path.read_text(encoding="utf-8")
            self.assertEqual(guide_again.count("## Judge diff coverage advisory"), 1)

    def test_pass_verdict_with_all_files_covered_emits_no_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            repo, task_ref = self._setup_ready_task(
                tmp,
                "cov-clean",
                {"src/app.py": "def greet():\n    return 'hello'\n"},
            )
            args = argparse.Namespace(
                id="cov-clean",
                factory="work",
                project="proj-cov-clean",
                report="All files covered.",
                predicted="pass",
                engine="codex",
                retro="no",
                retro_reason=None,
                decide=[],
                changes_json=json.dumps(
                    [{"behavior": "Updated greet() in src/app.py", "plan_ref": "Phase 1"}]
                ),
                evidence_note=None,
                note=None,
                question=None,
            )
            res = judge_verdict(args, kind="pass")
            verdict = res.data
            self.assertEqual(verdict["kind"], "pass")
            self.assertNotIn("uncovered_diff_files", verdict)
            self.assertNotIn("advisory_notes", verdict)
            self.assertFalse(any("coverage advisory" in line for line in res.lines), res.lines)

            head = _git(repo, "rev-parse", "HEAD")
            judge_land_backup(argparse.Namespace(id="cov-clean", factory="work", project="proj-cov-clean"))
            judge_land_record(
                argparse.Namespace(
                    id="cov-clean", factory="work", project="proj-cov-clean", backup=None, head=head, summary=None
                )
            )
            judge_land_verify(argparse.Namespace(id="cov-clean", factory="work", project="proj-cov-clean"))
            human_gate_page_write(
                argparse.Namespace(
                    id="cov-clean",
                    factory="work",
                    project="proj-cov-clean",
                    guide="# Review Guide\n\nAll good.",
                    guide_file=None,
                    message=None,
                )
            )
            guide_text = (task_ref.task_dir / "guide.md").read_text(encoding="utf-8")
            self.assertNotIn("## Judge diff coverage advisory", guide_text)

    def test_evidence_owed_emits_no_coverage_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            _repo, _task_ref = self._setup_ready_task(
                tmp,
                "cov-owed",
                {"src/app.py": "def greet():\n    return 'hello'\n"},
            )
            args = argparse.Namespace(
                id="cov-owed",
                factory="work",
                project="proj-cov-owed",
                report="Need reviewer output.",
                owed="reviewer",
                case=[],
            )
            res = judge_verdict(args, kind="evidence-owed")
            self.assertEqual(res.data["kind"], "evidence-owed")
            self.assertNotIn("uncovered_diff_files", res.data)
            self.assertNotIn("advisory_notes", res.data)

    def test_round_verdict_records_advisory_without_mutating_task_notes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            _repo, task_ref = self._setup_ready_task(
                tmp,
                "cov-round",
                {
                    "src/app.py": "def greet():\n    return 'hello'\n",
                    "src/unmentioned.py": "X = 1\n",
                },
            )
            args = argparse.Namespace(
                id="cov-round",
                factory="work",
                project="proj-cov-round",
                report="Needs fix.",
                predicted="round",
                engine="codex",
                decide=[],
                changes_json=json.dumps(
                    [{"behavior": "Updated greet() in src/app.py", "plan_ref": "Phase 1"}]
                ),
                evidence_note=None,
                note=[("Fix edge case", "bug")],
                question=None,
            )
            res = judge_verdict(args, kind="round")
            verdict = res.data
            self.assertEqual(verdict["kind"], "round")
            self.assertEqual(verdict["uncovered_diff_files"], ["src/unmentioned.py"])
            self.assertEqual(len(verdict["advisory_notes"]), 1)
            st = load_state(task_ref)
            # Soft advisory must NOT pollute st["notes"] (only the explicit judge --note is added).
            self.assertEqual(len(st["notes"]), 1)
            self.assertEqual(st["notes"][0]["text"], "Fix edge case")


if __name__ == "__main__":
    unittest.main()
