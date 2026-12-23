"""End-to-end engine & daemon restart tests for timeout work recovery and stall vs check diagnostics."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cli_helpers import (
    DISABLED_HERDR_PATH,
    FAKE_HC_PATH,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)

from runweld.engine.results import assignment_scope
from runweld.state import db
from runweld.state.store import load_state


class TestEngineTimeoutWorkRecovery(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="runweld-eng-timeout-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = init_state_env(self.root)
        env = patch.dict(
            os.environ,
            {
                "RUNWELD_HC_BIN": str(FAKE_HC_PATH),
                "RUNWELD_HERDR_BIN": str(DISABLED_HERDR_PATH),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.repo = make_repo(self.root, "rec-proj")
        onboard_repo(self.repo, state_dir=self.state)
        self.cli("task", "start", "trec", "--goal", "Verify timeout recovery")
        project = db.get_project_by_checkout(self.repo)
        self.task, _ = db.get_task(project.id, "trec")
        self.addCleanup(self.cli, "daemon", "stop", check=False)
        self.addCleanup(self.cli, "stop", "trec", check=False)

    def cli(self, *args: str, check: bool = True):
        return run_cli(list(args), cwd=self.repo, state_dir=self.state, check=check)

    def waits_for(self, predicate, message: str, timeout: float = 20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if val := predicate():
                return val
            time.sleep(0.05)
        log = self.task.task_dir / "logs" / "run.log"
        self.fail(f"{message}\n{log.read_text(encoding='utf-8') if log.is_file() else ''}")

    def _prepare_two_phase_build(
        self,
        *,
        check_1: str = "test -f src/1.txt",
        rationale_1: str | None = None,
        phase_checks: dict[int, list[str]] | None = None,
    ) -> None:
        complete_clarify("trec", result="Write two files.", cwd=self.repo, state_dir=self.state)
        self.cli("prototype", "skip", "trec", "--by", "Tester", "--words", "Proceed")
        self.cli("plan", "start", "trec")
        (self.task.task_dir / "plan.md").write_text(
            "# Two phases\n\n## Phases\n\n"
            "### Phase 1: Write file 1\nTerritory: src/1.txt\nWaits: none\n\n"
            "### Phase 2: Write file 2\nTerritory: src/2.txt\nWaits: 1\n\n"
            "## Done\n\n1. Check files — you check\n",
            encoding="utf-8",
        )
        (self.task.task_dir / "summary.md").write_text("Write two files.\n", encoding="utf-8")
        self.cli("plan", "compile", "trec")
        resolved_phase_checks = (
            phase_checks
            if phase_checks is not None
            else {1: [check_1], 2: ["test -f src/2.txt"]}
        )
        write_run_contract(
            self.task.task_dir,
            phase_checks=resolved_phase_checks,
            rationales={1: rationale_1} if rationale_1 else None,
        )
        satisfy_baseline("trec", cwd=self.repo, state_dir=self.state)
        rev = json.loads(self.cli("plan", "review", "trec", "--json").stdout)["revision"]
        self.cli("plan", "approve", "trec", "--revision", rev, "--by", "Tester", "--words", "Proceed")

    def test_daemon_restarts_after_commit_without_json_recovers_once_without_rerunning_implementer(self) -> None:
        """build#recovery-evidence: interruption after commit before JSON recovers via missing checks once."""
        check_log = self.root / "phase1-check.log"
        self._prepare_two_phase_build(
            check_1=f"test -f src/1.txt && echo ran >> {check_log}",
            rationale_1=f"Checks only src/1.txt in Phase 1 territory and appends one marker line to {check_log}.",
        )
        runner = self.root / "fake-codex-crash"
        runner.write_text(
            f"#!{sys.executable}\n"
            + r'''import json, os, pathlib, re, subprocess, sys
prompt = sys.stdin.read()
m = re.search(r"· Phase (\d+):", prompt)
if not m:
    sys.exit(0)
n = m.group(1)
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
with (task / f"calls-{n}").open("a", encoding="utf-8") as fh:
    fh.write("called\n")
if n == "1":
    p = pathlib.Path("src/1.txt")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("phase1-ok\n", encoding="utf-8")
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "add", "src/1.txt"], check=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "commit", "-m", "feat: write src/1.txt"], check=True)
    print(json.dumps({"type": "item.started", "item": {"type": "command_execution", "id": "cmd1", "command": "test -f src/1.txt"}}), flush=True)
    sys.exit(124)
payload = {"status": "blocked", "reason": "question", "question": "Confirm phase 2?"}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}), flush=True)
''',
            encoding="utf-8",
        )
        runner.chmod(0o755)

        started = json.loads(
            self.cli("run", "trec", "--detach", "--json", "--runner-bin", f"codex={runner}").stdout
        )
        self.assertIn(started["outcome"], ("started", "finished_immediately"), started)

        self.waits_for(
            lambda: load_state(self.task)["plan"]["phases"][0]["status"] == "done"
            and load_state(self.task).get("build_blocker") is not None,
            "Phase 1 did not recover and advance to Phase 2",
        )

        # Repeated daemon restarts must never double-apply Phase 1 or re-run its implementer.
        for _ in range(2):
            self.cli("daemon", "stop")
            self.cli("daemon", "start")
            time.sleep(0.2)

        st = load_state(self.task)
        self.assertEqual(st["plan"]["phases"][0]["status"], "done")
        self.assertEqual((self.task.task_dir / "calls-1").read_text(encoding="utf-8").splitlines(), ["called"])
        self.assertEqual(check_log.read_text(encoding="utf-8").splitlines(), ["ran"])
        self.assertEqual(sum(ev["action"] == "build.phase.done" for ev in st["history"]), 1)
        self.assertEqual(sum(ev["action"] == "build.phase.report" for ev in st["history"]), 1)
        p1_attempts = [a for a in db.list_attempts(self.task.pk) if a["subkey"] == "phase-1"]
        self.assertEqual(len(p1_attempts), 1)
        self.assertEqual(p1_attempts[0]["status"], "done")
        self.assertTrue(p1_attempts[0]["applied_at"])

    def test_interruption_after_saved_validated_result_applies_once_across_repeated_daemon_restarts(self) -> None:
        """build#attempt-result: Branch A applies once and is idempotent across repeated daemon restarts."""
        self._prepare_two_phase_build()
        self.cli("build", "phase", "start", "1", "trec")
        st = load_state(self.task)
        before_head = git_run(["rev-parse", "HEAD"], cwd=self.task.worktree)
        (self.task.worktree / "src" / "1.txt").write_text("saved-once\n", encoding="utf-8")
        git_run(["add", "src/1.txt"], cwd=self.task.worktree)
        git_run(["commit", "-m", "feat: saved result commit"], cwd=self.task.worktree)
        after_head = git_run(["rev-parse", "HEAD"], cwd=self.task.worktree)

        att = db.insert_attempt(
            self.task.pk,
            stage="build",
            subkey="phase-1",
            role="implementer",
            provider="codex",
            status="running",
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": assignment_scope(self.task, st, "implementer_phase", "phase-1"),
                "subkey": "phase-1",
                "before_head": before_head,
            },
        )
        db.finish_attempt(
            att["id"],
            status="done",
            result_head=after_head,
            result_json={
                "status": "done",
                "became": "Wrote src/1.txt",
                "commits": [after_head],
                "checks": {"test -f src/1.txt": "passed"},
            },
        )

        runner = self.root / "fake-codex-p2"
        runner.write_text(
            f"#!{sys.executable}\n"
            + r'''import json, os, pathlib, re, sys
prompt = sys.stdin.read()
m = re.search(r"· Phase (\d+):", prompt)
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
with (task / "invoked-phases").open("a", encoding="utf-8") as fh:
    fh.write((m.group(1) if m else "other") + "\n")
payload = {"status": "blocked", "reason": "question", "question": "Phase 2 ready?"}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}), flush=True)
''',
            encoding="utf-8",
        )
        runner.chmod(0o755)

        res = json.loads(self.cli("run", "trec", "--json", "--runner-bin", f"codex={runner}").stdout)
        self.assertEqual(res["outcome"], "waiting_human", res)

        for _ in range(2):
            self.cli("daemon", "stop")
            self.cli("daemon", "start")
            time.sleep(0.2)

        st_after = load_state(self.task)
        self.assertEqual(st_after["plan"]["phases"][0]["status"], "done")
        self.assertEqual((self.task.task_dir / "invoked-phases").read_text(encoding="utf-8").splitlines(), ["2"])
        self.assertEqual(sum(ev["action"] == "build.phase.done" for ev in st_after["history"]), 1)
        self.assertEqual(sum(ev["action"] == "build.phase.report" for ev in st_after["history"]), 1)

    def test_live_status_distinguishes_running_check_vs_stalled_worker_and_recovers_after_check_interruption(
        self,
    ) -> None:
        """build#recovery-evidence: task status distinguishes running child check vs stalled worker and recovers."""
        check_log = self.root / "recovered-check.log"
        self._prepare_two_phase_build(
            check_1=f"test -f src/1.txt && echo ok >> {check_log}",
            rationale_1=f"Checks only src/1.txt in Phase 1 territory and appends one marker line to {check_log}.",
        )
        release_check = self.task.task_dir / "release-check"
        runner = self.root / "fake-codex-live-check"
        runner.write_text(
            f"#!{sys.executable}\n"
            + f'''import json, os, pathlib, re, signal, subprocess, sys, time
prompt = sys.stdin.read()
m = re.search(r"· Phase (\\d+):", prompt)
phase = m.group(1) if m else "other"
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
with (task / f"live-calls-{{phase}}").open("a", encoding="utf-8") as fh:
    fh.write("called\\n")
if phase == "1":
    p = pathlib.Path("src/1.txt")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("live-check-ok\\n", encoding="utf-8")
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "add", "src/1.txt"], check=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "commit", "-m", "feat: phase 1 work"], check=True)
    print(json.dumps({{"type": "item.started", "item": {{"type": "command_execution", "id": "chk1", "command": "pytest tests/test_phase1.py"}}}}), flush=True)
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, sys, time; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); time.sleep(25)",
            "pytest tests/test_phase1.py",
        ],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    def _cleanup(_sig, _frame):
        child.terminate()
        sys.exit(143)
    signal.signal(signal.SIGTERM, _cleanup)
    (task / "check-running").touch()
    deadline = time.monotonic() + 15.0
    while not pathlib.Path({str(release_check)!r}).is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
    # Exit non-zero simulating timeout right during the test/check before returning JSON!
    sys.exit(124)
payload = {{"status": "blocked", "reason": "question", "question": "Confirm phase 2?"}}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}), flush=True)
''',
            encoding="utf-8",
        )
        runner.chmod(0o755)

        started = json.loads(
            self.cli("run", "trec", "--detach", "--json", "--runner-bin", f"codex={runner}").stdout
        )
        self.assertIn(started["outcome"], ("started", "finished_immediately"), started)
        self.waits_for((self.task.task_dir / "check-running").is_file, "child check never started")

        # While the child test/check is live, `task status --json` must report wait_reason="running_check"!
        live_status = self.waits_for(
            lambda: (
                st := json.loads(self.cli("task", "status", "trec", "--json").stdout)["display_status"]
            )
            if json.loads(self.cli("task", "status", "trec", "--json").stdout)["display_status"].get("wait_reason")
            == "running_check"
            else None,
            "task status did not report wait_reason=running_check while child test was running",
        )
        self.assertEqual(live_status["wait_reason"], "running_check")
        self.assertIn("Running test/check", live_status["reason"])

        # Release the worker so it exits 124 (timed out during check without JSON).
        release_check.touch()
        self.waits_for(
            lambda: load_state(self.task)["plan"]["phases"][0]["status"] == "done"
            and load_state(self.task).get("build_blocker") is not None,
            "Phase 1 did not recover from missing check after interruption",
        )
        self.assertEqual((self.task.task_dir / "live-calls-1").read_text(encoding="utf-8").splitlines(), ["called"])
        self.assertEqual(check_log.read_text(encoding="utf-8").splitlines(), ["ok"])

    def test_explicit_user_stop_after_commit_never_auto_resumes_on_daemon_restart(self) -> None:
        """build#recovery-evidence: runweld stop after commit without JSON blocks auto-resume & preserves commits."""
        self._prepare_two_phase_build()
        runner = self.root / "fake-codex-stop"
        runner.write_text(
            f"#!{sys.executable}\n"
            + r'''import os, pathlib, signal, subprocess, sys, time
sys.stdin.read()
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
with (task / "calls-stop").open("a", encoding="utf-8") as fh:
    fh.write("called\n")
p = pathlib.Path("src/1.txt")
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text("committed-before-stop\n", encoding="utf-8")
subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "add", "src/1.txt"], check=True)
subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "commit", "-m", "feat: commit before stop"], check=True)
(task / "committed").touch()
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
time.sleep(20)
''',
            encoding="utf-8",
        )
        runner.chmod(0o755)

        started = json.loads(
            self.cli("run", "trec", "--detach", "--json", "--runner-bin", f"codex={runner}").stdout
        )
        self.assertIn(started["outcome"], ("started", "finished_immediately"), started)
        self.waits_for((self.task.task_dir / "committed").is_file, "worker did not commit before stop")

        stopped = json.loads(self.cli("stop", "trec", "--json").stdout)
        self.assertTrue(stopped["stopped"])
        commit_head = git_run(["rev-parse", "HEAD"], cwd=self.task.worktree)

        # Daemon restarts MUST NOT auto-resume the stopped task.
        self.cli("daemon", "stop")
        self.cli("daemon", "start")
        time.sleep(0.4)
        self.assertEqual(load_state(self.task)["plan"]["phases"][0]["status"], "in progress")
        self.assertEqual((self.task.task_dir / "calls-stop").read_text(encoding="utf-8").splitlines(), ["called"])

        # Explicit `runweld run` on the stopped committed attempt without JSON MUST stay blocked and preserve commits.
        explicit = json.loads(
            self.cli("run", "trec", "--json", "--runner-bin", f"codex={runner}", check=False).stdout
        )
        self.assertEqual(explicit["outcome"], "failed", explicit)
        self.assertEqual(explicit["state"], "blocked", explicit)
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=self.task.worktree), commit_head)
        self.assertEqual((self.task.task_dir / "calls-stop").read_text(encoding="utf-8").splitlines(), ["called"])
        self.assertTrue(explicit.get("owner_options"))

    def test_timeout_with_empty_phase_checks_blocks_cleanly_and_preserves_commit(self) -> None:
        """Empty [checks.phases].'1' on timed-out committed work blocks for owner without crashing."""
        self._prepare_two_phase_build(phase_checks={})
        runner = self.root / "fake-codex-empty-checks-timeout"
        runner.write_text(
            f"#!{sys.executable}\n"
            + r'''import os, pathlib, subprocess, sys
sys.stdin.read()
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
with (task / "calls-empty-checks").open("a", encoding="utf-8") as fh:
    fh.write("called\n")
p = pathlib.Path("src/1.txt")
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text("committed-without-preconfig-checks\n", encoding="utf-8")
subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "add", "src/1.txt"], check=True)
subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=/dev/null", "commit", "-m", "feat: write src/1.txt"], check=True)
sys.exit(124)
''',
            encoding="utf-8",
        )
        runner.chmod(0o755)

        res = json.loads(
            self.cli("run", "trec", "--json", "--runner-bin", f"codex={runner}", check=False).stdout
        )
        commit_head = git_run(["rev-parse", "HEAD"], cwd=self.task.worktree)
        self.assertEqual(res["outcome"], "failed", res)
        self.assertEqual(res["state"], "blocked", res)
        self.assertNotIn("missing-phase-binding", str(res.get("error") or ""))
        diag = res.get("diagnostics") or {}
        self.assertEqual(diag.get("branch_decision"), "block_for_owner", diag)
        self.assertEqual((diag.get("git") or {}).get("new_commits"), [commit_head])
        self.assertTrue(
            any("pre-configured local checks for automatic timeout recovery" in r for r in (diag.get("block_reasons") or [])),
            diag,
        )
        self.assertEqual((self.task.task_dir / "calls-empty-checks").read_text(encoding="utf-8").splitlines(), ["called"])
        self.assertEqual(load_state(self.task)["plan"]["phases"][0]["status"], "in progress")
        self.assertEqual(
            (self.task.worktree / "src" / "1.txt").read_text(encoding="utf-8"),
            "committed-without-preconfig-checks\n",
        )
        self.assertTrue(res.get("owner_options"))

        # Subsequent plain `run` stays blocked without relaunching the implementer or losing the commit.
        res2 = json.loads(
            self.cli("run", "trec", "--json", "--runner-bin", f"codex={runner}", check=False).stdout
        )
        self.assertEqual(res2["outcome"], "failed", res2)
        self.assertEqual(res2["state"], "blocked", res2)
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=self.task.worktree), commit_head)
        self.assertEqual((self.task.task_dir / "calls-empty-checks").read_text(encoding="utf-8").splitlines(), ["called"])


if __name__ == "__main__":
    unittest.main()
