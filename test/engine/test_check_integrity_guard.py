"""Behavioral CLI, workflow, and autonomous engine tests for approved check/baseline integrity guards."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from cli_helpers import (
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    stop_test_runtime,
    write_run_contract,
)

from runweld.engine.runner import TaskOrchestrator
from runweld.state.store import load_state, resolve_task_ref


def _seed_file(repo: Path, rel: str, content: str, msg: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    git_run(["add", rel], cwd=repo)
    git_run(["commit", "-m", msg], cwd=repo)
    return git_run(["rev-parse", "HEAD"], cwd=repo)


def _write_fake_runner(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _setup_task_to_review(
    repo: Path,
    state_dir: Path,
    task_id: str,
    *,
    plan_md: str,
    territory_files: list[tuple[str, str]],
    phase_check: str = "test -f src/app.py",
) -> tuple[Path, Path, str]:
    start = json.loads(
        run_cli(
            ["task", "start", task_id, "--goal", f"Goal for {task_id}", "--json"],
            cwd=repo,
            state_dir=state_dir,
            check=True,
        ).stdout
    )
    tree = Path(start["worktree"])
    tdir = Path(start["task_dir"])
    complete_clarify(task_id, result=f"Scope for {task_id}", cwd=tree, state_dir=state_dir)
    run_cli(["prototype", "skip", "--by", "Owner", "--words", "skip proto"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["plan", "start"], cwd=tree, state_dir=state_dir, check=True)
    (tdir / "plan.md").write_text(plan_md, encoding="utf-8")
    write_run_contract(tdir, phase_checks={1: [phase_check]})
    run_cli(["plan", "compile"], cwd=tree, state_dir=state_dir, check=True)
    (tdir / "summary.md").write_text(f"Summary for {task_id}.\n", encoding="utf-8")
    rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout)["revision"]
    satisfy_baseline(cwd=tree, state_dir=state_dir)
    run_cli(
        ["plan", "approve", "--revision", rev, "--by", "Owner", "--words", "approved"],
        cwd=tree,
        state_dir=state_dir,
        check=True,
    )

    run_cli(["build", "phase", "start", "1"], cwd=tree, state_dir=state_dir, check=True)
    for rel, content in territory_files:
        p = tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        git_run(["add", rel], cwd=tree)
    git_run(["commit", "-m", f"feat({task_id}): implement phase 1"], cwd=tree)
    sha = git_run(["rev-parse", "HEAD"], cwd=tree)
    run_cli(
        ["build", "phase", "report", "1", "--became", "Completed phase 1", "--commit", sha, "--check", phase_check, "passed"],
        cwd=tree,
        state_dir=state_dir,
        check=True,
    )
    run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=state_dir, check=True)
    return tree, tdir, sha


def _complete_checks_and_review(tree: Path, state_dir: Path, head: str) -> tuple[Path, Path]:
    run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", head], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", head], cwd=tree, state_dir=state_dir, check=True)
    rb = json.loads(run_cli(["review", "brief", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout)
    run_cli(["review", "complete", "--assignment", rb["assignment"], "--range", rb["range"]], cwd=tree, state_dir=state_dir, check=True)
    jb = json.loads(run_cli(["judge", "brief", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout)
    return Path(rb["brief"]), Path(jb["brief"])


def _pass_judge_and_publish_guide(tree: Path, state_dir: Path, head: str, change_desc: str = "Implemented Phase 1") -> Path:
    run_cli(
        [
            "judge",
            "verdict",
            "pass",
            "--report",
            "Verified.",
            "--predicted",
            "pass",
            "--retro",
            "no",
            "--engine",
            "codex",
            "--changes-json",
            json.dumps([{"behavior": change_desc, "plan_ref": "Phase 1"}]),
        ],
        cwd=tree,
        state_dir=state_dir,
        check=True,
    )
    run_cli(["judge", "land", "backup"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["judge", "land", "record", "--head", head, "--summary", "Retained verified task history"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["judge", "land", "verify"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["human-gate", "page", "write", "--guide", "Inspect the changes."], cwd=tree, state_dir=state_dir, check=True)
    return Path(run_cli(["task", "path"], cwd=tree, state_dir=state_dir, check=True).stdout.strip()) / "guide.md"


class CheckIntegrityGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-check-guard-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.sdir = init_state_env(self.root)
        self.repo = make_repo(self.root, "app")
        _seed_file(
            self.repo,
            "pyproject.toml",
            "[tool.pytest.ini_options]\ntimeout = 600\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n",
            "chore: add pyproject",
        )
        _seed_file(
            self.repo,
            "src/app.py",
            "def greet(name: str) -> str:\n    return f'hello {name}'\n",
            "feat: add app",
        )
        _seed_file(
            self.repo,
            "test/test_app.py",
            "import unittest\nfrom src.app import greet\n\nclass AppTests(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(greet('a'), 'hello a')\n",
            "test: add unit test",
        )
        _seed_file(
            self.repo,
            "baselines/greeting.snap",
            "hello world\n",
            "test: add baseline snapshot",
        )
        onboard_repo(
            self.repo,
            state_dir=self.sdir,
            finish_how="ff-only",
        )
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.sdir),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(stop_test_runtime, self.repo, self.sdir)

    def test_unplanned_timeout_increase_and_skip_block_judge_pass_until_reverted(self) -> None:
        plan_md = (
            "# Plan\n\n## Phases\n\n### Phase 1: Update greeting\n"
            "Territory: src/app.py, pyproject.toml, test/test_app.py\nWaits: none\n\n"
            "Update greeting output.\n\n## Done\n\n1. Greeting updated — you check\n"
        )
        tree, _tdir, sha = _setup_task_to_review(
            self.repo,
            self.sdir,
            "timeout-skip",
            plan_md=plan_md,
            territory_files=[
                ("src/app.py", "def greet(name: str) -> str:\n    return f'hi {name}'  # noqa: E501\n"),
                ("pyproject.toml", "[tool.pytest.ini_options]\ntimeout = 1800\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n"),
                (
                    "test/test_app.py",
                    "import unittest\nfrom src.app import greet\n\nclass AppTests(unittest.TestCase):\n    @unittest.skip('flaky')\n    def test_greet(self):\n        self.assertEqual(greet('a'), 'hi a')\n",
                ),
            ],
        )

        # Pre-review detection on review start & deviation list
        rev_start = run_cli(["review", "start"], cwd=tree, state_dir=self.sdir, check=True)
        self.assertIn("Check/baseline integrity alert", rev_start.stdout)

        dev_list = json.loads(run_cli(["review", "deviation", "list", "--json"], cwd=tree, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(dev_list["head"], sha)
        cats = {item["category"] for item in dev_list["blocking"]}
        self.assertEqual(cats, {"threshold_loosened", "test_suppression"})
        self.assertEqual(len(dev_list["blocking"]), 3)

        r_brief, j_brief = _complete_checks_and_review(tree, self.sdir, sha)
        for brief_path in (r_brief, j_brief):
            text = brief_path.read_text(encoding="utf-8")
            self.assertIn("Check/baseline integrity alerts", text)
            self.assertIn("timeout=600", text)
            self.assertIn("timeout=1800", text)
            self.assertIn("runweld review deviation approve", text)

        # Judge pass is mechanically blocked.
        blocked_pass = run_cli(
            [
                "judge",
                "verdict",
                "pass",
                "--report",
                "Looks fine.",
                "--predicted",
                "pass",
                "--retro",
                "no",
                "--engine",
                "codex",
                "--changes-json",
                json.dumps([{"behavior": "Updated greeting", "plan_ref": "Phase 1"}]),
            ],
            cwd=tree,
            state_dir=self.sdir,
            check=False,
        )
        self.assertNotEqual(blocked_pass.returncode, 0)
        self.assertIn("check-integrity-blocked", blocked_pass.stderr)

        # Revert the weakenings via a Fix cycle -> unblocks with zero brief bloat!
        rb_info = json.loads(run_cli(["review", "brief", "--json"], cwd=tree, state_dir=self.sdir, check=True).stdout)
        run_cli(
            [
                "review",
                "finding",
                "--assignment",
                rb_info["assignment"],
                "--range",
                rb_info["range"],
                "--kind",
                "defect",
                "--where",
                "pyproject.toml:2",
                "--text",
                "Revert unplanned timeout increase and test skip",
            ],
            cwd=tree,
            state_dir=self.sdir,
            check=True,
        )
        run_cli(["review", "fix", "start"], cwd=tree, state_dir=self.sdir, check=True)
        (tree / "src/app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
        (tree / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\ntimeout = 600\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n",
            encoding="utf-8",
        )
        (tree / "test/test_app.py").write_text(
            "import unittest\nfrom src.app import greet\n\nclass AppTests(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(greet('a'), 'hi a')\n",
            encoding="utf-8",
        )
        git_run(["add", "src/app.py", "pyproject.toml", "test/test_app.py"], cwd=tree)
        git_run(["commit", "-m", "fix: revert timeout and test suppressions"], cwd=tree)
        new_sha = git_run(["rev-parse", "HEAD"], cwd=tree)
        run_cli(["review", "fix", "report", "--became", "Reverted weakenings", "--commit", new_sha], cwd=tree, state_dir=self.sdir, check=True)
        run_cli(["review", "fix", "done"], cwd=tree, state_dir=self.sdir, check=True)

        r_brief2, j_brief2 = _complete_checks_and_review(tree, self.sdir, new_sha)
        self.assertNotIn("Check/baseline integrity", r_brief2.read_text(encoding="utf-8"))
        self.assertNotIn("Check/baseline integrity", j_brief2.read_text(encoding="utf-8"))

        guide_path = _pass_judge_and_publish_guide(tree, self.sdir, new_sha, "Updated greeting")
        self.assertNotIn("Approved check & baseline deviations", guide_path.read_text(encoding="utf-8"))

    def test_baseline_only_edit_flagged_with_product_changed_false_and_blocks_pass(self) -> None:
        plan_md = (
            "# Plan\n\n## Phases\n\n### Phase 1: Fix output\n"
            "Territory: src/app.py, baselines/greeting.snap\nWaits: none\n\n"
            "Fix greeting.\n\n## Done\n\n1. Greeting fixed — you check\n"
        )
        # Note: Territory mentions baselines/greeting.snap? Let's NOT declare baseline in plan!
        unplanned_plan_md = (
            "# Plan\n\n## Phases\n\n### Phase 1: Fix output\n"
            "Territory: .\nWaits: none\n\n"
            "Fix greeting logic.\n\n## Done\n\n1. Greeting fixed — you check\n"
        )
        del plan_md
        tree, _tdir, sha = _setup_task_to_review(
            self.repo,
            self.sdir,
            "baseline-swap",
            plan_md=unplanned_plan_md,
            territory_files=[("baselines/greeting.snap", "hi world\n")],
        )
        run_cli(["review", "start"], cwd=tree, state_dir=self.sdir, check=True)
        dev_list = json.loads(run_cli(["review", "deviation", "list", "--json"], cwd=tree, state_dir=self.sdir, check=True).stdout)
        self.assertFalse(dev_list["product_changed"])
        self.assertEqual(len(dev_list["blocking"]), 1)
        item = dev_list["blocking"][0]
        self.assertEqual(item["category"], "baseline_modified")
        self.assertFalse(item["product_changed"])
        self.assertEqual(item["path"], "baselines/greeting.snap")

        r_brief, j_brief = _complete_checks_and_review(tree, self.sdir, sha)
        self.assertIn("no product code changed", r_brief.read_text(encoding="utf-8"))
        self.assertIn("no product code changed", j_brief.read_text(encoding="utf-8"))

        blocked_pass = run_cli(
            [
                "judge",
                "verdict",
                "pass",
                "--report",
                "ok",
                "--predicted",
                "pass",
                "--retro",
                "no",
                "--engine",
                "codex",
                "--changes-json",
                json.dumps([{"behavior": "Changed snapshot", "plan_ref": "Phase 1"}]),
            ],
            cwd=tree,
            state_dir=self.sdir,
            check=False,
        )
        self.assertNotEqual(blocked_pass.returncode, 0)
        self.assertIn("check-integrity-blocked", blocked_pass.stderr)

    def test_owner_deviation_approval_is_scoped_audited_in_guide_and_never_excuses_unrelated_or_future_items(self) -> None:
        plan_md = (
            "# Plan\n\n## Phases\n\n### Phase 1: Update greeting\n"
            "Territory: src/app.py, pyproject.toml, test/test_app.py\nWaits: none\n\n"
            "Update greeting.\n\n## Done\n\n1. Greeting updated — you check\n"
        )
        tree, _tdir, sha = _setup_task_to_review(
            self.repo,
            self.sdir,
            "scoped-dev",
            plan_md=plan_md,
            territory_files=[
                ("src/app.py", "def greet(name: str) -> str:\n    return f'yo {name}'\n"),
                ("pyproject.toml", "[tool.pytest.ini_options]\ntimeout = 1800\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n"),
                (
                    "test/test_app.py",
                    "import unittest\nfrom src.app import greet\n\nclass AppTests(unittest.TestCase):\n    @unittest.skip('temp')\n    def test_greet(self):\n        self.assertEqual(greet('a'), 'yo a')\n",
                ),
            ],
        )
        run_cli(["review", "start"], cwd=tree, state_dir=self.sdir, check=True)
        _complete_checks_and_review(tree, self.sdir, sha)

        dev_list = json.loads(run_cli(["review", "deviation", "list", "--json"], cwd=tree, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(len(dev_list["blocking"]), 2)
        item_timeout = next(i for i in dev_list["blocking"] if i["category"] == "threshold_loosened")
        item_skip = next(i for i in dev_list["blocking"] if i["category"] == "test_suppression")

        # Approve ONLY item_timeout -> records audit trail, does NOT excuse item_skip!
        ap1 = json.loads(
            run_cli(
                [
                    "review",
                    "deviation",
                    "approve",
                    "--item",
                    item_timeout["id"],
                    "--by",
                    "Oleg",
                    "--reason",
                    "Integration suite needs 1800s on shared CI runner",
                    "--json",
                ],
                cwd=tree,
                state_dir=self.sdir,
                check=True,
            ).stdout
        )
        dev_rec = ap1["deviation"]
        self.assertEqual(dev_rec["item_id"], item_timeout["id"])
        self.assertEqual(dev_rec["old_value"], "timeout=600")
        self.assertEqual(dev_rec["new_value"], "timeout=1800")
        self.assertEqual(dev_rec["by"], "Oleg")
        self.assertEqual(dev_rec["reason"], "Integration suite needs 1800s on shared CI runner")
        self.assertEqual(dev_rec["head"], sha)
        self.assertTrue(dev_rec["at"])
        self.assertEqual(ap1["remaining_blocking"], [item_skip["id"]])

        # Judge pass STILL fails because item_skip is unapproved!
        still_blocked = run_cli(
            [
                "judge",
                "verdict",
                "pass",
                "--report",
                "pass",
                "--predicted",
                "pass",
                "--retro",
                "no",
                "--engine",
                "codex",
                "--changes-json",
                json.dumps([{"behavior": "Updated greeting", "plan_ref": "Phase 1"}]),
            ],
            cwd=tree,
            state_dir=self.sdir,
            check=False,
        )
        self.assertNotEqual(still_blocked.returncode, 0)
        self.assertIn(item_skip["id"], still_blocked.stderr)
        self.assertNotIn(item_timeout["id"], still_blocked.stderr)

        # Now approve item_skip -> both approved -> judge pass succeeds and guide.md surfaces the audit trail!
        run_cli(
            [
                "review",
                "deviation",
                "approve",
                "--item",
                item_skip["id"],
                "--by",
                "Oleg",
                "--reason",
                "Tracked in follow-up ticket",
            ],
            cwd=tree,
            state_dir=self.sdir,
            check=True,
        )
        guide_path = _pass_judge_and_publish_guide(tree, self.sdir, sha, "Updated greeting")
        guide_text = guide_path.read_text(encoding="utf-8")
        self.assertIn("## Approved check & baseline deviations", guide_text)
        self.assertIn(item_timeout["id"], guide_text)
        self.assertIn("timeout=600", guide_text)
        self.assertIn("timeout=1800", guide_text)
        self.assertIn("Integration suite needs 1800s on shared CI runner", guide_text)
        self.assertIn(item_skip["id"], guide_text)
        self.assertIn("Tracked in follow-up ticket", guide_text)

        # Task state preserves full audit trail.
        st = load_state(resolve_task_ref(cwd=tree, task_id="scoped-dev"))
        self.assertEqual(len(st["review"]["deviations"]), 2)

        # A future task in the same repo with the same timeout increase is NOT excused!
        tree2, _tdir2, sha2 = _setup_task_to_review(
            self.repo,
            self.sdir,
            "second-task",
            plan_md=plan_md,
            territory_files=[
                ("pyproject.toml", "[tool.pytest.ini_options]\ntimeout = 1800\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n"),
            ],
        )
        run_cli(["review", "start"], cwd=tree2, state_dir=self.sdir, check=True)
        _complete_checks_and_review(tree2, self.sdir, sha2)
        second_blocked = run_cli(
            [
                "judge",
                "verdict",
                "pass",
                "--report",
                "pass",
                "--predicted",
                "pass",
                "--retro",
                "no",
                "--engine",
                "codex",
                "--changes-json",
                json.dumps([{"behavior": "Updated timeout", "plan_ref": "Phase 1"}]),
            ],
            cwd=tree2,
            state_dir=self.sdir,
            check=False,
        )
        self.assertNotEqual(second_blocked.returncode, 0)
        self.assertIn("check-integrity-blocked", second_blocked.stderr)

    def test_planned_config_new_regression_test_and_helper_refactor_have_zero_blocks_and_zero_brief_bloat(self) -> None:
        plan_md = (
            "# Plan\n\n## Phases\n\n### Phase 1: Planned timeout & test refactor\n"
            "Territory: pyproject.toml, src/app.py, test/test_app.py, test/helpers.py\nWaits: none\n\n"
            "Increase timeout to 1800 in pyproject.toml, add a regression test, and extract test helper.\n\n"
            "## Done\n\n1. Timeout and tests updated — you check\n"
        )
        tree, _tdir, sha = _setup_task_to_review(
            self.repo,
            self.sdir,
            "clean-work",
            plan_md=plan_md,
            territory_files=[
                ("pyproject.toml", "[tool.pytest.ini_options]\ntimeout = 1800\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n"),
                ("src/app.py", "def greet(name: str) -> str:\n    return f'hello {name.strip()}'\n"),
                (
                    "test/helpers.py",
                    "def assert_greeting(case, actual, expected):\n    case.assertEqual(actual, expected)\n",
                ),
                (
                    "test/test_app.py",
                    "import unittest\nfrom src.app import greet\nfrom test.helpers import assert_greeting\n\n"
                    "class AppTests(unittest.TestCase):\n"
                    "    def test_greet(self):\n"
                    "        assert_greeting(self, greet('a'), 'hello a')\n"
                    "    def test_greet_strips_whitespace(self):\n"
                    "        assert_greeting(self, greet(' b '), 'hello b')\n",
                ),
            ],
        )
        rev_start = run_cli(["review", "start"], cwd=tree, state_dir=self.sdir, check=True)
        self.assertNotIn("Check/baseline integrity alert", rev_start.stdout)

        dev_list = json.loads(run_cli(["review", "deviation", "list", "--json"], cwd=tree, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(dev_list["blocking"], [])
        self.assertEqual(len(dev_list["planned"]), 1)

        r_brief, j_brief = _complete_checks_and_review(tree, self.sdir, sha)
        self.assertNotIn("Check/baseline integrity", r_brief.read_text(encoding="utf-8"))
        self.assertNotIn("Owner-approved check/baseline", r_brief.read_text(encoding="utf-8"))
        self.assertNotIn("Check/baseline integrity", j_brief.read_text(encoding="utf-8"))
        self.assertNotIn("Owner-approved check/baseline", j_brief.read_text(encoding="utf-8"))

        guide_path = _pass_judge_and_publish_guide(tree, self.sdir, sha, "Updated timeout and regression tests")
        self.assertNotIn("Approved check & baseline deviations", guide_path.read_text(encoding="utf-8"))

    def test_autonomous_engine_blocks_judge_pass_until_owner_approves_deviation(self) -> None:
        plan_md = (
            "# Plan\n\n## Phases\n\n### Phase 1: Update greeting\n"
            "Territory: src/app.py, pyproject.toml\nWaits: none\n\n"
            "Update greeting output.\n\n## Done\n\n1. Greeting updated — you check\n"
        )
        tree, tdir, sha = _setup_task_to_review(
            self.repo,
            self.sdir,
            "auto-guard",
            plan_md=plan_md,
            territory_files=[
                ("src/app.py", "def greet(name: str) -> str:\n    return f'hey {name}'\n"),
                ("pyproject.toml", "[tool.pytest.ini_options]\ntimeout = 1800\n\n[tool.ruff.lint]\nignore = [\"E501\"]\n"),
            ],
        )
        run_cli(["review", "start"], cwd=tree, state_dir=self.sdir, check=True)

        fake_codex = _write_fake_runner(
            self.root / "fake_codex.py",
            """
import json, sys
args = sys.argv[1:]
out_path = None
for i, a in enumerate(args):
    if a == "-o" and i + 1 < len(args):
        out_path = args[i + 1]
prompt = sys.stdin.read()
if "Reviewer Brief" in prompt:
    payload = {
        "findings": [],
        "coverage": [{"req": "done:1", "status": "deferred_to_human", "evidence": "Manual check"}],
        "summary": "No defects",
    }
elif "Judge Brief" in prompt:
    payload = {
        "verdict": "pass",
        "report": "Ready to land.",
        "predicted": "pass",
        "retro": "no",
        "decisions": [],
        "changes": [{"behavior": "Updated greeting", "plan_ref": "Phase 1"}],
    }
else:
    payload = {
        "guide": "Check greeting output.",
        "merge_message": None,
        "history_note": None,
    }
txt = json.dumps(payload)
if out_path:
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(txt)
print(json.dumps({"type": "thread.started", "thread_id": "sess-1"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": txt}}))
""",
        )

        task_ref = resolve_task_ref(cwd=tree, task_id="auto-guard")
        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex), "claude": str(fake_codex)})
        res1 = asyncio.run(orch.drive_task(task_ref))
        self.assertEqual(res1["outcome"], "waiting_human")

        st1 = load_state(task_ref)
        blocker = st1.get("build_blocker") or {}
        self.assertEqual(blocker.get("reason"), "check_integrity")
        self.assertEqual(len(blocker.get("items") or []), 1)
        item_id = blocker["items"][0]["id"]
        self.assertEqual(st1["judge"]["verdicts"], [])

        # `runweld next` exposes the exact owner approval command.
        nxt = json.loads(run_cli(["next", "--json"], cwd=tree, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(
            any("review deviation approve" in str(a.get("command") or "") and item_id in str(a.get("command") or "") for a in nxt.get("actions") or []),
            f"expected deviation approve action in next: {nxt.get('actions')}",
        )

        # `--clear-blocker` cannot bypass an unapproved check weakening!
        res_bypass = asyncio.run(orch.drive_task(task_ref, clear_blocker=True))
        self.assertEqual(res_bypass["outcome"], "waiting_human")
        self.assertEqual((load_state(task_ref).get("build_blocker") or {}).get("reason"), "check_integrity")

        # Owner approves the exact deviation -> clears blocker -> resuming passes, lands, and writes guide.md!
        run_cli(
            [
                "review",
                "deviation",
                "approve",
                "--item",
                item_id,
                "--by",
                "Oleg",
                "--reason",
                "Approved slow runner timeout for this task",
            ],
            cwd=tree,
            state_dir=self.sdir,
            check=True,
        )
        self.assertIsNone(load_state(task_ref).get("build_blocker"))

        res2 = asyncio.run(orch.drive_task(task_ref))
        self.assertEqual(res2["outcome"], "waiting_human")
        st2 = load_state(task_ref)
        self.assertEqual(st2["stage"], "human-gate")
        guide_text = (tdir / "guide.md").read_text(encoding="utf-8")
        self.assertIn("## Approved check & baseline deviations", guide_text)
        self.assertIn(item_id, guide_text)
        self.assertIn("timeout=600", guide_text)
        self.assertIn("timeout=1800", guide_text)
        self.assertIn("Approved slow runner timeout for this task", guide_text)
        self.assertIn(sha[:12], guide_text)


if __name__ == "__main__":
    unittest.main()
