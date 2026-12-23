"""End-to-end CLI behavioral tests for Judge `retro` flag and owner-gated `runweld finish retro`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from cli_helpers import complete_clarify, satisfy_baseline, write_run_contract

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN = REPO_ROOT / "bin" / "runweld"


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return proc


def _git(args: list[str], *, cwd: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return _run(["git", *args], cwd=cwd, env=env, check=True).stdout.strip()


def _cli(args: list[str], *, cwd: Path, state_dir: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["RUNWELD_STATE_DIR"] = str(state_dir)
    env["RUNWELD_NO_AUTO_UPDATE"] = "1"
    return _run([str(BIN), *args], cwd=cwd, env=env, check=check)


class TestJudgeRetroLessonsCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-jrl-cli-")
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.factory_dir = self.root / "factory"
        self.repo = self.root / "shopfront"
        self.repo.mkdir(parents=True)

        _git(["init", "-b", "main"], cwd=self.repo)
        _git(["config", "user.name", "Tester"], cwd=self.repo)
        _git(["config", "user.email", "tester@example.com"], cwd=self.repo)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "search.py").write_text("def search(q, items):\n    return [x for x in items if q in x]\n", encoding="utf-8")
        _git(["add", "."], cwd=self.repo)
        _git(["commit", "-m", "initial"], cwd=self.repo)

        _cli(["factory", "init", "work", str(self.factory_dir)], cwd=self.repo, state_dir=self.state_dir, check=True)
        _cli(
            [
                "profile", "add", "default", "--factory", "work",
                "--primary", "gpt-5", "--primary-provider", "codex", "--primary-effort", "high",
                "--secondary", "gpt-5-mini", "--secondary-provider", "codex", "--secondary-effort", "medium",
            ],
            cwd=self.repo,
            state_dir=self.state_dir,
            check=True,
        )
        _cli(
            [
                "project", "onboard", "--factory", "work", "--profile", "default",
                "--phase-check", "test -f src/search.py",
                "--full-check", "true",
                "--required-check", "true",
                "--finish-how", "ff-only",
                "--finish-target", "main",
            ],
            cwd=self.repo,
            state_dir=self.state_dir,
            check=True,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare_reviewed_task(self, task_id: str, *, goal: str, finish_how: str = "ff-only") -> tuple[Path, Path, str]:
        started = json.loads(
            _cli(
                ["task", "start", task_id, "--goal", goal, "--finish-how", finish_how, "--json"],
                cwd=self.repo,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        tree = Path(started["worktree"])
        tdir = Path(started["task_dir"])

        complete_clarify(result=goal, cwd=tree, state_dir=self.state_dir)
        _cli(["prototype", "skip", "--by", "Owner", "--words", "skip"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["plan", "start"], cwd=tree, state_dir=self.state_dir, check=True)
        (tdir / "plan.md").write_text(
            f"# Plan: {task_id}\n\n## Phases\n\n### Phase 1: Implement\nTerritory: src/search.py\nWaits: none\n\n## Done\n\n1. Search works — you check\n",
            encoding="utf-8",
        )
        write_run_contract(tdir, phase_checks={1: ["test -f src/search.py"]})
        _cli(["plan", "compile"], cwd=tree, state_dir=self.state_dir, check=True)
        (tdir / "summary.md").write_text(f"{goal}\n", encoding="utf-8")
        satisfy_baseline(cwd=tree, state_dir=self.state_dir)
        rev = json.loads(_cli(["plan", "review", "--json"], cwd=tree, state_dir=self.state_dir, check=True).stdout)["revision"]
        _cli(["plan", "approve", "--revision", rev, "--by", "Owner", "--words", "approve"], cwd=tree, state_dir=self.state_dir, check=True)

        _cli(["build", "phase", "start", "1"], cwd=tree, state_dir=self.state_dir, check=True)
        (tree / "src" / "search.py").write_text(
            f"# {task_id}\ndef search(q, items):\n    return [x for x in items if q.lower() in x.lower()]\n",
            encoding="utf-8",
        )
        _git(["add", "src/search.py"], cwd=tree)
        _git(["commit", "-m", f"feat: {task_id}"], cwd=tree)
        head = _git(["rev-parse", "HEAD"], cwd=tree)
        _cli(
            ["build", "phase", "report", "1", "--became", f"Implemented {task_id}", "--commit", head, "--check", "test -f src/search.py", "passed"],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )
        _cli(["build", "phase", "done", "1"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["review", "start"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["review", "checks", "record", "--cmd", "true", "--exit", "0", "--head", head], cwd=tree, state_dir=self.state_dir, check=True)
        brief = json.loads(_cli(["review", "brief", "--json"], cwd=tree, state_dir=self.state_dir, check=True).stdout)
        _cli(
            ["review", "complete", "--assignment", brief["assignment"], "--range", brief["range"]],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )
        return tree, tdir, head

    def _land_and_accept(self, tree: Path, head: str, *, message: str | None = None) -> None:
        _cli(["judge", "land", "backup"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["judge", "land", "record", "--head", head], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["judge", "land", "verify"], cwd=tree, state_dir=self.state_dir, check=True)
        page_cmd = ["human-gate", "page", "write", "--guide", "# Review Guide\n\nCheck search.\n"]
        if message:
            page_cmd.extend(["--message", message])
        _cli(page_cmd, cwd=tree, state_dir=self.state_dir, check=True)
        page = json.loads(_cli(["human-gate", "page", "show", "--json"], cwd=tree, state_dir=self.state_dir, check=True).stdout)
        _cli(
            ["human-gate", "accept", "--by", "Owner", "--words", "Accepted", "--page-revision", page["revision"]],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )

    def test_clean_task_requires_retro_flag_stays_silent_after_finish_and_creates_no_retro_files(self) -> None:
        tree, tdir, head = self._prepare_reviewed_task("clean-task", goal="Case-insensitive search")
        changes = json.dumps([{"behavior": "Made search case-insensitive", "plan_ref": "Phase 1"}])

        # Missing --retro on pass -> rejected, judge.md not written.
        missing = _cli(
            ["judge", "verdict", "pass", "--report", "All green", "--engine", "codex", "--predicted", "pass", "--changes-json", changes],
            cwd=tree,
            state_dir=self.state_dir,
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("bad-retro", missing.stderr)
        self.assertFalse((tdir / "judge.md").exists())

        # --retro yes without --retro-reason -> rejected.
        missing_reason = _cli(
            ["judge", "verdict", "pass", "--report", "All green", "--engine", "codex", "--predicted", "pass", "--retro", "yes", "--changes-json", changes],
            cwd=tree,
            state_dir=self.state_dir,
        )
        self.assertNotEqual(missing_reason.returncode, 0)
        self.assertIn("bad-retro", missing_reason.stderr)
        self.assertFalse((tdir / "judge.md").exists())

        # Clean pass with --retro no -> persisted in verdict, judge.md, and report.md.
        passed = json.loads(
            _cli(
                [
                    "judge", "verdict", "pass", "--report", "Routine clean change",
                    "--engine", "codex", "--predicted", "pass", "--retro", "no",
                    "--changes-json", changes, "--json",
                ],
                cwd=tree,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        self.assertEqual(passed["retro"], "no")
        self.assertIsNone(passed["retro_reason"])
        judge_md = (tdir / "judge.md").read_text(encoding="utf-8")
        self.assertIn("- Retro: no", judge_md)

        self._land_and_accept(tree, head)

        # finish apply on clean task stays completely silent about retro (no nagging!).
        fin_txt = _cli(["finish", "apply"], cwd=tree, state_dir=self.state_dir, check=True)
        self.assertNotIn("retro", fin_txt.stdout.lower())
        self.assertNotIn("lesson", fin_txt.stdout.lower())

        report_md = (tdir / "report.md").read_text(encoding="utf-8")
        self.assertIn("retro=no", report_md)

        # Running `finish retro` on a clean task proposes nothing and creates no files.
        proj_lessons = self.factory_dir / "projects" / "shopfront" / "lessons.md"
        shared_lessons = self.factory_dir / "shared" / "lessons.md"
        retro_txt = _cli(["finish", "retro", "clean-task"], cwd=self.repo, state_dir=self.state_dir, check=True)
        self.assertIn("No actionable lessons to propose", retro_txt.stdout)
        retro_json = json.loads(
            _cli(["finish", "retro", "clean-task", "--json"], cwd=self.repo, state_dir=self.state_dir, check=True).stdout
        )
        self.assertFalse(retro_json["recommendation"]["recommended"])
        self.assertEqual(retro_json["candidates"], [])
        self.assertFalse(proj_lessons.exists())
        self.assertFalse(shared_lessons.exists())
        self.assertFalse((tdir / "retro.md").exists())

    def test_retro_recommended_flow_classifies_sanitizes_routes_previews_applies_and_deduplicates(self) -> None:
        # Configure a machine-local project secret so we prove it is scrubbed before preview/apply.
        local_secret_file = self.state_dir / "local" / "work" / "shopfront.toml"
        local_secret_file.parent.mkdir(parents=True, exist_ok=True)
        local_secret_file.write_text('[env]\nSTRIPE_KEY = "sk_live_secretvalue999"\n', encoding="utf-8")

        tree, tdir, head1 = self._prepare_reviewed_task("retro-task", goal="Search with empty-query handling", finish_how="merge-request")

        # First verdict is a pass with an unplanned_ok exception; human gate then catches regressions & records a wish.
        changes1 = json.dumps([
            {"behavior": "Case-insensitive search", "plan_ref": "Phase 1"},
            {"behavior": "Normalized trailing newline", "plan_ref": None, "unplanned_ok": True, "why": "Formatter alignment"},
        ])
        _cli(
            [
                "judge", "verdict", "pass", "--report", "Initial pass",
                "--engine", "codex", "--predicted", "pass", "--retro", "no",
                "--changes-json", changes1,
            ],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )
        _cli(["judge", "land", "backup"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["judge", "land", "record", "--head", head1], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["judge", "land", "verify"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["human-gate", "page", "write", "--guide", "# Guide\n\nCheck search.", "--message", "feat: search"], cwd=tree, state_dir=self.state_dir, check=True)

        # Human Gate catches:
        #   1) Project-specific regression mentioning file, Playwright E2E, local secret, Bearer token, and local path
        #   2) General cross-project workflow lesson (clarify-miss, zero stack/file specifics)
        #   3) New feature wish (cause=task) -> must NOT become a lesson
        n1 = json.loads(
            _cli(
                [
                    "human-gate", "note", "add", "--cause", "bug", "--json", "--text",
                    f"Playwright E2E missed empty-query crash in {tree}/src/search.py with sk_live_secretvalue999 and Bearer topsecretbearer99",
                ],
                cwd=tree,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        n2 = json.loads(
            _cli(
                [
                    "human-gate", "note", "add", "--cause", "clarify-miss", "--json", "--text",
                    "Always confirm empty-input expectations during clarify before planning",
                ],
                cwd=tree,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        _cli(
            [
                "human-gate", "note", "add", "--cause", "task", "--text",
                "Add keyboard shortcuts for search results",
            ],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )

        # Run feedback round fixing the two regressions and tagging --source.
        _cli(["build", "round", "start"], cwd=tree, state_dir=self.state_dir, check=True)
        (tree / "src" / "search.py").write_text(
            "def search(q, items):\n    q = q.strip()\n    return [] if not q else [x for x in items if q.lower() in x.lower()]\n",
            encoding="utf-8",
        )
        _git(["add", "src/search.py"], cwd=tree)
        _git(["commit", "-m", "fix: handle empty query"], cwd=tree)
        head2 = _git(["rev-parse", "HEAD"], cwd=tree)
        _cli(["build", "round", "report", "--became", "Handled empty query", "--commit", head2], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["human-gate", "note", "edit", str(n1["n"]), "--source", "P1"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["human-gate", "note", "edit", str(n2["n"]), "--source", "missed"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["build", "round", "done"], cwd=tree, state_dir=self.state_dir, check=True)

        # Cycle 2 review + judge pass with --retro yes --retro-reason ...
        _cli(["review", "checks", "record", "--cmd", "true", "--exit", "0", "--head", head2], cwd=tree, state_dir=self.state_dir, check=True)
        rb2 = json.loads(_cli(["review", "brief", "--json"], cwd=tree, state_dir=self.state_dir, check=True).stdout)
        _cli(["review", "complete", "--assignment", rb2["assignment"], "--range", rb2["range"]], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(
            [
                "judge", "verdict", "pass", "--report", "Empty-query regression fixed",
                "--retro", "yes", "--retro-reason", "Human gate caught empty-query crash after initial pass",
                "--changes-json", json.dumps([
                    {"behavior": "Return empty list for blank query", "plan_ref": "Round 1"},
                    {"behavior": "Normalized trailing newline", "plan_ref": None, "unplanned_ok": True, "why": "Formatter alignment"},
                ]),
            ],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )

        # judge.md reflects updated retro=yes and retro_reason even though verdict #1 had retro=no.
        judge_md = (tdir / "judge.md").read_text(encoding="utf-8")
        self.assertIn("- Retro: yes", judge_md)
        self.assertIn("- Retro Reason: Human gate caught empty-query crash after initial pass", judge_md)

        # Land, accept, link PR, confirm finish -> recommends retro in both JSON and text!
        _cli(["judge", "land", "backup"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["judge", "land", "record", "--head", head2, "--summary", "Retained feature and empty-query fix commits"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["judge", "land", "verify"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["human-gate", "page", "write", "--guide", "# Guide\n\nCheck empty query.", "--message", "feat: search"], cwd=tree, state_dir=self.state_dir, check=True)
        page2 = json.loads(_cli(["human-gate", "page", "show", "--json"], cwd=tree, state_dir=self.state_dir, check=True).stdout)
        _cli(["human-gate", "accept", "--by", "Owner", "--words", "Looks great", "--page-revision", page2["revision"]], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["finish", "apply"], cwd=tree, state_dir=self.state_dir, check=True)
        _cli(["finish", "link", "https://example.test/pr/101"], cwd=tree, state_dir=self.state_dir, check=True)
        confirm_proc = _cli(["finish", "confirm", "--json"], cwd=tree, state_dir=self.state_dir, check=True)
        confirm_data = json.loads(confirm_proc.stdout)
        self.assertTrue(confirm_data["retro"]["recommended"])
        self.assertEqual(confirm_data["retro"]["command"], "runweld finish retro retro-task")
        self.assertIn("Human gate caught empty-query crash", confirm_data["retro"]["reason"])

        report_md = (tdir / "report.md").read_text(encoding="utf-8")
        self.assertIn("retro=yes", report_md)
        self.assertIn("Human gate caught empty-query crash after initial pass", report_md)

        proj_lessons = self.factory_dir / "projects" / "shopfront" / "lessons.md"
        shared_lessons = self.factory_dir / "shared" / "lessons.md"

        # 1. Preview mode touches ZERO files, classifies/routes/sanitizes properly.
        preview_txt = _cli(["finish", "retro", "retro-task"], cwd=self.repo, state_dir=self.state_dir, check=True)
        self.assertIn("Preview only — no files modified", preview_txt.stdout)
        preview = json.loads(
            _cli(["finish", "retro", "retro-task", "--json"], cwd=self.repo, state_dir=self.state_dir, check=True).stdout
        )
        self.assertEqual(preview["mode"], "preview")
        self.assertEqual(preview["applied"], [])
        self.assertFalse(proj_lessons.exists(), "preview must never create project lessons.md")
        self.assertFalse(shared_lessons.exists(), "preview must never create shared lessons.md")

        candidates = preview["candidates"]
        proj_cands = [c for c in candidates if c["scope"] == "project"]
        shared_cands = [c for c in candidates if c["scope"] == "shared"]
        self.assertTrue(proj_cands, candidates)
        self.assertTrue(shared_cands, candidates)
        self.assertEqual(proj_cands[0]["target"], str(proj_lessons))
        self.assertEqual(shared_cands[0]["target"], str(shared_lessons))

        # Verify sanitization across all candidate prose fields.
        all_prose = " ".join(
            f"{c['rule']} {c['example']} {c['why_missed']} {c['prevention']}"
            for c in candidates
        )
        self.assertNotIn("sk_live_secretvalue999", all_prose)
        self.assertNotIn("topsecretbearer99", all_prose)
        self.assertNotIn(str(self.root), all_prose)
        # Verify shared lessons never leak project stack/E2E commands.
        shared_prose = " ".join(f"{c['rule']} {c['prevention']}" for c in shared_cands).lower()
        self.assertNotIn("playwright", shared_prose)
        self.assertNotIn("src/search.py", shared_prose)
        # Verify wishes and accepted exceptions are excluded.
        self.assertFalse(any("keyboard shortcuts" in c["rule"].lower() for c in candidates), candidates)
        self.assertFalse(any("trailing newline" in c["rule"].lower() for c in candidates), candidates)
        self.assertTrue(any("keyboard shortcuts" in w["text"].lower() for w in preview["excluded"]["new_wishes"]))
        self.assertTrue(any("trailing newline" in e["text"].lower() for e in preview["excluded"]["accepted_exceptions"]))

        # 2. Apply ONLY the project candidate by ID -> writes ONLY project lessons.md!
        proj_id = proj_cands[0]["id"]
        apply_one = json.loads(
            _cli(
                ["finish", "retro", "retro-task", "--apply", proj_id, "--json"],
                cwd=self.repo,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        self.assertEqual([a["id"] for a in apply_one["applied"]], [proj_id])
        self.assertTrue(proj_lessons.is_file())
        self.assertFalse(shared_lessons.exists(), "unapproved shared lesson must not be written")
        proj_content_1 = proj_lessons.read_text(encoding="utf-8")
        self.assertNotIn("sk_live_secretvalue999", proj_content_1)
        self.assertNotIn(str(self.root), proj_content_1)

        # 3. Re-applying the same ID deduplicates deterministically (zero change on disk).
        apply_dup = json.loads(
            _cli(
                ["finish", "retro", "retro-task", "--apply", proj_id, "--json"],
                cwd=self.repo,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        self.assertEqual(apply_dup["applied"], [])
        self.assertEqual([s["id"] for s in apply_dup["skipped_duplicates"]], [proj_id])
        self.assertEqual(proj_lessons.read_text(encoding="utf-8"), proj_content_1)

        # 4. Applying `all` writes only the remaining unapplied lesson(s) and skips the already-written one.
        apply_all = json.loads(
            _cli(
                ["finish", "retro", "retro-task", "--apply", "all", "--json"],
                cwd=self.repo,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        self.assertIn(proj_id, [s["id"] for s in apply_all["skipped_duplicates"]])
        self.assertTrue(shared_lessons.is_file())
        shared_content_1 = shared_lessons.read_text(encoding="utf-8")
        self.assertIn("empty-input", shared_content_1.lower())

        # 5. Repeating `--apply all` writes 0 entries and leaves both files byte-for-byte identical.
        apply_all_again = json.loads(
            _cli(
                ["finish", "retro", "retro-task", "--apply", "all", "--json"],
                cwd=self.repo,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        self.assertEqual(apply_all_again["applied"], [])
        self.assertEqual(len(apply_all_again["skipped_duplicates"]), len(candidates))
        self.assertEqual(shared_lessons.read_text(encoding="utf-8"), shared_content_1)

    def test_finish_apply_recommends_retro_when_judge_flags_yes_without_human_notes(self) -> None:
        tree, tdir, head = self._prepare_reviewed_task("judge-flagged", goal="Pagination boundary check")
        _cli(
            [
                "judge", "verdict", "pass", "--report", "Passed after fixing data gap",
                "--engine", "codex", "--predicted", "pass",
                "--retro", "yes", "--retro-reason", "Seed non-empty pagination fixtures before verification",
                "--changes-json", json.dumps([{"behavior": "Added pagination bounds", "plan_ref": "Phase 1"}]),
            ],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )
        self._land_and_accept(tree, head)

        fin_txt = _cli(["finish", "apply"], cwd=tree, state_dir=self.state_dir, check=True)
        self.assertIn("Retro recommended", fin_txt.stdout)
        self.assertIn("Seed non-empty pagination fixtures before verification", fin_txt.stdout)
        self.assertIn("runweld finish retro judge-flagged", fin_txt.stdout)

        preview = json.loads(
            _cli(["finish", "retro", "judge-flagged", "--json"], cwd=self.repo, state_dir=self.state_dir, check=True).stdout
        )
        self.assertEqual(len(preview["candidates"]), 1)
        self.assertEqual(preview["candidates"][0]["scope"], "shared")
        self.assertFalse((self.factory_dir / "shared" / "lessons.md").exists())
        self.assertIn("- Retro: yes", (tdir / "judge.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
