"""Behavioral unit tests for post-timeout/interruption diagnostics and safe committed-work recovery."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from unittest import mock

from cli_helpers import DISABLED_HERDR_PATH, FAKE_HC_PATH

from runweld.core.models import TaskRef
from runweld.core.resources import set_slot_limits
from runweld.core.schema import initial_task_state
from runweld.engine.recovery import (
    inspect_attempt_recovery,
    inspect_worker_activity,
    record_recovery_check,
)
from runweld.engine.results import apply_result, assignment_scope
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import classify_task_status, read_run_status_record
from runweld.engine.worker import worker_result_path
from runweld.git_ops.verify import head_sha
from runweld.git_ops.worktree import list_phase_worktrees
from runweld.state import db
from runweld.state.store import load_state, write_task_run_toml
from runweld.workflow.spec_plan import compute_live_plan_revision
from runweld.workflow.workspace import prepare_phase_worktree


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path, branch: str = "main") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Runweld Test")
    _git(repo_dir, "config", "user.email", "test@example.invalid")
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "seed.py").write_text("SEED = 1\n", encoding="utf-8")
    _git(repo_dir, "add", "src/seed.py")
    _git(repo_dir, "commit", "-m", "chore: seed")
    if branch != "main":
        _git(repo_dir, "checkout", "-b", branch)
    return head_sha(repo_dir)


def _commit_file(tree: Path, rel: str, content: str, msg: str) -> str:
    path = tree / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(tree, "add", rel)
    _git(tree, "commit", "-m", msg)
    return head_sha(tree)


def _spawn_dead_pid() -> tuple[int, str]:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    tok = db.process_start_token(proc.pid)
    proc.wait(timeout=5)
    deadline = time.monotonic() + 2.0
    while db.pid_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return proc.pid, tok


def _write_fake_codex(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


class _TimeoutRecoveryBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-timeout-rec-")
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.state_dir),
                "RUNWELD_HC_BIN": str(FAKE_HC_PATH),
                "RUNWELD_HERDR_BIN": str(DISABLED_HERDR_PATH),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        set_slot_limits(agents=2, checks=1)
        self.factory_root = self.root / "factory"
        self.factory_root.mkdir(parents=True, exist_ok=True)
        (self.factory_root / "factory.toml").write_text(
            '[profiles.default.primary]\nprovider = "codex"\nmodel = "gpt-5"\n\n'
            '[profiles.default.secondary]\nprovider = "codex"\nmodel = "gpt-5-mini"\n',
            encoding="utf-8",
        )
        proj_dir = self.factory_root / "projects" / "demo"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "project.toml").write_text(
            'profile = "default"\n\n[checks]\nfull = []\nrequired = []\n\n[finish]\nhow = "ff-only"\ntarget = "main"\n',
            encoding="utf-8",
        )
        db.register_factory("f1", self.factory_root)
        self.checkout = self.root / "repo"
        self.base_head = _init_repo(self.checkout, branch="main")
        self.project = db.register_project("f1", "demo", self.checkout)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_build_task(
        self,
        task_id: str,
        *,
        phases: list[dict[str, Any]] | None = None,
        phase_checks: dict[str, list[str]] | None = None,
    ) -> tuple[TaskRef, Path, str]:
        branch = f"task/{task_id}"
        tree = self.root / "worktrees" / task_id
        _git(self.checkout, "worktree", "add", "-b", branch, str(tree), "main")
        base = head_sha(tree)
        task_dir = self.factory_root / "projects" / "demo" / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        resolved_phases = phases or [
            {
                "n": 1,
                "title": "Core module",
                "territory": ["src/a.py"],
                "grants": [],
                "waits": [],
                "status": "in progress",
                "report": None,
            },
            {
                "n": 2,
                "title": "Followup module",
                "territory": ["src/b.py"],
                "grants": [],
                "waits": [1],
                "status": "waiting",
                "report": None,
            },
        ]
        resolved_checks = (
            phase_checks
            if phase_checks is not None
            else {str(p["n"]): [f"test -f {p['territory'][0]}"] for p in resolved_phases}
        )
        run_cfg = {
            "profile": "default",
            "tiers": {
                "primary": {"provider": "codex", "model": "gpt-5"},
                "secondary": {"provider": "codex", "model": "gpt-5-mini"},
            },
            "executors": {},
            "checks": {
                "full": [],
                "required": [],
                "phases": resolved_checks,
            },
            "runtime": {},
            "requirements": {},
            "finish": {"how": "ff-only", "target": "main"},
        }
        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Implement timeout work recovery",
            bug=False,
            branch=branch,
            base=base,
            worktree=str(tree),
            run_config=run_cfg,
        )
        state["stage"] = "build"
        state["alloc"]["setup_done"] = True
        state["plan"]["phases"] = resolved_phases
        write_task_run_toml(task_dir, run_cfg)
        (task_dir / "spec.md").write_text("# Spec\n\n## Why\nTest.\n\n## Spec\nnone\n", encoding="utf-8")
        plan_lines = ["# Plan\n\n## Phases\n"]
        for p in resolved_phases:
            waits_str = ", ".join(str(w) for w in p["waits"]) if p["waits"] else "none"
            plan_lines.append(
                f"\n### Phase {p['n']}: {p['title']}\nTerritory: {', '.join(p['territory'])}\nWaits: {waits_str}\n"
            )
        plan_lines.append("\n## Done\n\n1. Works — you check\n")
        (task_dir / "plan.md").write_text("".join(plan_lines), encoding="utf-8")
        (task_dir / "summary.md").write_text("Build plan.\n", encoding="utf-8")
        rev = compute_live_plan_revision(task_dir, state)
        state["plan"]["status"] = "approved"
        state["plan"]["approved"] = {"revision": rev, "by": "Tester", "words": "Go"}
        ref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=state,
        )
        return ref, tree, base


class TestWorkerActivityDistinction(_TimeoutRecoveryBase):
    def test_distinguishes_running_child_check_from_stalled_worker_build_recovery_evidence(self) -> None:
        task_ref, _tree, _base = self._make_build_task("t-distinguish")
        st = load_state(task_ref)

        parent_with_check = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import subprocess, time; "
                    "p = subprocess.Popen(['sh', '-c', 'sleep 30 # pytest tests/test_demo.py'], "
                    "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                    "time.sleep(30)"
                ),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        stalled_parent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            p1_tok = db.process_start_token(parent_with_check.pid)
            while time.monotonic() < deadline:
                if db.list_descendant_processes(parent_with_check.pid, pgid=parent_with_check.pid, root_token=p1_tok):
                    break
                time.sleep(0.05)

            att_check = db.insert_attempt(
                task_ref.pk,
                stage="build",
                subkey="phase-1",
                role="implementer",
                provider="codex",
                status="running",
                worker_pid=parent_with_check.pid,
                worker_pgid=parent_with_check.pid,
                worker_start_token=p1_tok,
            )
            wdir_check = task_ref.task_dir / "logs" / f"attempt-{att_check['id']}.worker"
            wdir_check.mkdir(parents=True, exist_ok=True)
            (wdir_check / "heartbeat").touch()
            (wdir_check / "provider.json").write_text(
                json.dumps({"pid": parent_with_check.pid, "pgid": parent_with_check.pid, "token": p1_tok}),
                encoding="utf-8",
            )
            (wdir_check / "events.jsonl").write_text(
                json.dumps({"kind": "tool", "tool_id": "t1", "text": "pytest tests/test_demo.py"}) + "\n",
                encoding="utf-8",
            )

            act_check = inspect_worker_activity(
                wdir_check,
                configured_checks=["pytest tests/test_demo.py"],
                attempt=att_check,
            )
            self.assertEqual(act_check["process"]["state"], "running_check")
            self.assertEqual(act_check["process"]["wait_reason"], "running_check")
            self.assertTrue(act_check["process"]["running_checks"])
            self.assertTrue(act_check["last_activity"]["open_tool_is_check"])
            self.assertEqual(act_check["last_activity"]["interrupted_during"], "running_check")

            disp_check = classify_task_status(task_ref, st, live_process=True, attempts=[att_check])
            self.assertEqual(disp_check["state"], "running")
            self.assertEqual(disp_check["wait_reason"], "running_check")
            self.assertIn("Running test/check", disp_check["reason"])

            p2_tok = db.process_start_token(stalled_parent.pid)
            att_stalled = db.insert_attempt(
                task_ref.pk,
                stage="build",
                subkey="phase-1",
                role="implementer",
                provider="codex",
                status="running",
                worker_pid=stalled_parent.pid,
                worker_pgid=stalled_parent.pid,
                worker_start_token=p2_tok,
            )
            wdir_stalled = task_ref.task_dir / "logs" / f"attempt-{att_stalled['id']}.worker"
            wdir_stalled.mkdir(parents=True, exist_ok=True)
            hb = wdir_stalled / "heartbeat"
            hb.touch()
            old_ts = time.time() - 120.0
            os.utime(hb, (old_ts, old_ts))
            (wdir_stalled / "provider.json").write_text(
                json.dumps({"pid": stalled_parent.pid, "pgid": stalled_parent.pid, "token": p2_tok}),
                encoding="utf-8",
            )
            (wdir_stalled / "events.jsonl").write_text(
                json.dumps({"kind": "thinking", "text": "Analyzing code..."}) + "\n",
                encoding="utf-8",
            )

            act_stalled = inspect_worker_activity(
                wdir_stalled,
                configured_checks=["pytest tests/test_demo.py"],
                attempt=att_stalled,
            )
            self.assertEqual(act_stalled["process"]["state"], "stalled_worker")
            self.assertEqual(act_stalled["process"]["wait_reason"], "stalled_worker")
            self.assertEqual(act_stalled["process"]["running_checks"], [])
            self.assertEqual(act_stalled["last_activity"]["interrupted_during"], "stalled_worker")

            disp_stalled = classify_task_status(task_ref, st, live_process=True, attempts=[att_stalled])
            self.assertEqual(disp_stalled["state"], "running")
            self.assertEqual(disp_stalled["wait_reason"], "stalled_worker")
            self.assertIn("Stalled worker", disp_stalled["reason"])
        finally:
            for proc in (parent_with_check, stalled_parent):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=5)


class TestTimeoutCommittedWorkRecovery(_TimeoutRecoveryBase):
    def test_timeout_after_clean_in_territory_commit_runs_only_missing_checks_and_applies_once_build_recovery_evidence(
        self,
    ) -> None:
        check_marker = self.root / "check-runs.log"
        check_1 = f"test -f src/a.py && echo c1 >> {check_marker}"
        check_2 = f"grep -q OK src/a.py && echo c2 >> {check_marker}"
        task_ref, _tree, _base = self._make_build_task(
            "t-timeout-ok",
            phase_checks={"1": [check_1, check_2], "2": ["test -f src/b.py"]},
        )

        calls_log = self.root / "codex-calls.log"
        fake_codex = _write_fake_codex(
            self.root / "fake-codex",
            f"""
import json, pathlib, re, subprocess, sys
prompt = sys.stdin.read()
m = re.search(r"· Phase (\\d+):", prompt)
phase = m.group(1) if m else "other"
with pathlib.Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"phase-{{phase}}\\n")
if phase == "1":
    path = pathlib.Path("src/a.py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("STATUS = 'OK'\\n", encoding="utf-8")
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "add", "src/a.py"], check=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-m", "feat: implement a"], check=True)
    # Emit an open check tool event, then exit non-zero without structured JSON (simulating timeout during check).
    print(json.dumps({{"type": "item.started", "item": {{"type": "command_execution", "id": "chk1", "command": {check_2!r}}}}}), flush=True)
    sys.exit(124)
payload = {{"status": "blocked", "reason": "question", "question": "Confirm phase 2?"}}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}), flush=True)
""",
        )

        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=20.0))

        self.assertEqual(res["outcome"], "waiting_human", res)
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["phase-1", "phase-2"])
        st = load_state(task_ref)
        phase1 = st["plan"]["phases"][0]
        self.assertEqual(phase1["status"], "done")
        self.assertEqual(phase1["report"]["checks"], {check_1: "passed", check_2: "passed"})
        self.assertEqual(len(phase1["report"]["commits"]), 1)
        self.assertEqual(check_marker.read_text(encoding="utf-8").splitlines(), ["c1", "c2"])

        p1_att = next(a for a in db.list_attempts(task_ref.pk) if a["subkey"] == "phase-1")
        self.assertEqual(p1_att["status"], "done")
        self.assertTrue(p1_att["applied_at"])
        self.assertFalse(apply_result(task_ref, p1_att, [["build", "phase", "done", "1", task_ref.task_id]]))

    def test_partial_recovery_checks_resume_only_missing_check_without_rerunning_passed_one_build_recovery_evidence(
        self,
    ) -> None:
        check_marker = self.root / "partial-checks.log"
        check_1 = f"test -f src/a.py && echo c1 >> {check_marker}"
        check_2 = f"grep -q OK src/a.py && echo c2 >> {check_marker}"
        task_ref, tree, base = self._make_build_task(
            "t-partial-check",
            phase_checks={"1": [check_1, check_2], "2": ["test -f src/b.py"]},
        )
        st = load_state(task_ref)
        dead_pid, dead_tok = _spawn_dead_pid()
        sha = _commit_file(tree, "src/a.py", "STATUS = 'OK'\n", "feat: add a")
        att = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-1",
            role="implementer",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_tok,
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": assignment_scope(task_ref, st, "implementer_phase", "phase-1"),
                "subkey": "phase-1",
                "before_head": base,
            },
        )
        record_recovery_check(task_ref, att["id"], sha, check_1, {"cmd": check_1, "head": sha, "exit_code": 0, "passed": True})

        calls_log = self.root / "partial-codex-calls.log"
        fake_codex = _write_fake_codex(
            self.root / "fake-codex-partial",
            f"""
import json, pathlib, re, sys
prompt = sys.stdin.read()
m = re.search(r"· Phase (\\d+):", prompt)
phase = m.group(1) if m else "other"
with pathlib.Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"phase-{{phase}}\\n")
payload = {{"status": "blocked", "reason": "question", "question": "Confirm phase 2?"}}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}), flush=True)
""",
        )

        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=20.0))

        self.assertEqual(res["outcome"], "waiting_human", res)
        # Implementer MUST NOT be called for Phase 1; only Phase 2 runs!
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["phase-2"])
        self.assertEqual(check_marker.read_text(encoding="utf-8").splitlines(), ["c2"])
        self.assertEqual(load_state(task_ref)["plan"]["phases"][0]["status"], "done")

    def test_failing_recovery_check_preserves_commits_blocks_and_clear_blocker_retries_check_only_build_recovery_evidence(
        self,
    ) -> None:
        gate_file = self.root / "allow-pass"
        check_cmd = f"test -f {gate_file}"
        task_ref, tree, _base = self._make_build_task(
            "t-check-fail",
            phase_checks={"1": [check_cmd], "2": ["test -f src/b.py"]},
        )
        calls_log = self.root / "fail-check-calls.log"
        fake_codex = _write_fake_codex(
            self.root / "fake-codex-fail-check",
            f"""
import json, pathlib, re, subprocess, sys
prompt = sys.stdin.read()
m = re.search(r"· Phase (\\d+):", prompt)
phase = m.group(1) if m else "other"
with pathlib.Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"phase-{{phase}}\\n")
if phase == "1":
    path = pathlib.Path("src/a.py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("VAL = 42\\n", encoding="utf-8")
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "add", "src/a.py"], check=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-m", "feat: write a.py"], check=True)
    sys.exit(124)
payload = {{"status": "blocked", "reason": "question", "question": "Confirm phase 2?"}}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}), flush=True)
""",
        )

        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        first = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=20.0))
        self.assertEqual(first["outcome"], "failed", first)
        self.assertEqual(first["state"], "blocked")
        self.assertIn("recovery phase check", first["error"])
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["phase-1"])
        preserved_head = head_sha(tree)
        self.assertEqual((tree / "src" / "a.py").read_text(encoding="utf-8"), "VAL = 42\n")
        self.assertEqual(first["diagnostics"]["git"]["new_commits"], [preserved_head])
        self.assertTrue(first["owner_options"])

        # Plain rerun stays blocked without re-running implementer or looping.
        plain = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=20.0))
        self.assertEqual(plain["outcome"], "failed")
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["phase-1"])

        # Once the check condition passes, --clear-blocker re-runs the check without re-implementing Phase 1!
        gate_file.touch()
        resumed = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref, clear_blocker=True), timeout=20.0))
        self.assertEqual(resumed["outcome"], "waiting_human", resumed)
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["phase-1", "phase-2"])
        self.assertEqual(load_state(task_ref)["plan"]["phases"][0]["status"], "done")
        self.assertEqual(head_sha(tree), preserved_head)

    def test_isolated_phase_worktree_recovers_committed_work_and_integrates_once_build_recovery_evidence(self) -> None:
        task_ref, tree, _base = self._make_build_task(
            "t-iso-timeout",
            phases=[
                {
                    "n": 1,
                    "title": "P1",
                    "territory": ["src/a.py"],
                    "grants": [],
                    "waits": [],
                    "status": "done",
                    "report": {"became": "done", "commits": []},
                },
                {
                    "n": 2,
                    "title": "P2",
                    "territory": ["src/b.py"],
                    "grants": [],
                    "waits": [],
                    "status": "in progress",
                    "report": None,
                },
                {
                    "n": 3,
                    "title": "P3",
                    "territory": ["src/c.py"],
                    "grants": [],
                    "waits": [2],
                    "status": "waiting",
                    "report": None,
                },
            ],
            phase_checks={"1": ["test -f src/a.py"], "2": ["test -f src/b.py"], "3": ["test -f src/c.py"]},
        )
        st = load_state(task_ref)
        pw = prepare_phase_worktree(task_ref, st, 2)
        phase_tree = pw["worktree"]
        phase_branch = pw["branch"]
        before_head = pw["base_head"]
        sha_p2 = _commit_file(phase_tree, "src/b.py", "B = 99\n", "feat: implement phase 2")
        dead_pid, dead_tok = _spawn_dead_pid()
        att = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-2",
            role="implementer",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_tok,
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": assignment_scope(task_ref, st, "implementer_phase", "phase-2"),
                "subkey": "phase-2",
                "before_head": before_head,
                "worktree": str(phase_tree),
                "branch": phase_branch,
            },
        )
        wdir = worker_result_path(task_ref, att["id"]).parent
        wdir.mkdir(parents=True, exist_ok=True)
        worker_result_path(task_ref, att["id"]).write_text(
            json.dumps({"ok": False, "timed_out": True, "output_head": sha_p2, "error": "codex timed out"}),
            encoding="utf-8",
        )
        db.finish_attempt(att["id"], status="failed", error="codex timed out", result_head=sha_p2)

        calls_log = self.root / "iso-codex-calls.log"
        fake_codex = _write_fake_codex(
            self.root / "fake-codex-iso",
            f"""
import json, pathlib, re, sys
prompt = sys.stdin.read()
m = re.search(r"· Phase (\\d+):", prompt)
phase = m.group(1) if m else "other"
with pathlib.Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"phase-{{phase}}\\n")
payload = {{"status": "blocked", "reason": "question", "question": "Confirm phase 3?"}}
text = json.dumps(payload)
out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(text, encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}), flush=True)
""",
        )

        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=3)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=20.0))

        self.assertEqual(res["outcome"], "waiting_human", res)
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["phase-3"])
        st_after = load_state(task_ref)
        self.assertEqual(st_after["plan"]["phases"][1]["status"], "done")
        self.assertEqual((tree / "src" / "b.py").read_text(encoding="utf-8"), "B = 99\n")
        self.assertEqual(list_phase_worktrees(self.project, "t-iso-timeout"), [])
        self.assertTrue(db.list_attempts(task_ref.pk)[0]["applied_at"])


class TestUnsafeBranchCGuards(_TimeoutRecoveryBase):
    def _insert_dead_phase_attempt(
        self,
        task_ref: TaskRef,
        before_head: str,
        *,
        status: str = "failed",
        error: str = "codex timed out after 1800s",
        result_head: str = "",
    ) -> dict[str, Any]:
        st = load_state(task_ref)
        dead_pid, dead_tok = _spawn_dead_pid()
        att = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-1",
            role="implementer",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_tok,
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": assignment_scope(task_ref, st, "implementer_phase", "phase-1"),
                "subkey": "phase-1",
                "before_head": before_head,
            },
        )
        if status != "running":
            finished = db.finish_attempt(att["id"], status=status, error=error, result_head=result_head)
            assert finished is not None
            return finished
        return att

    def _never_called_codex(self, name: str) -> tuple[Path, Path]:
        marker = self.root / f"{name}.called"
        exe = _write_fake_codex(
            self.root / name,
            f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text('called')\nsys.exit(99)\n",
        )
        return exe, marker

    def test_dirty_uncommitted_files_block_and_preserve_files_build_recovery_evidence(self) -> None:
        task_ref, tree, base = self._make_build_task("t-dirty")
        sha = _commit_file(tree, "src/a.py", "A = 1\n", "feat: commit a")
        dirty_file = tree / "src" / "wip.txt"
        dirty_file.write_text("do not lose me\n", encoding="utf-8")
        att = self._insert_dead_phase_attempt(task_ref, base, status="failed", result_head=sha)

        diag = inspect_attempt_recovery(task_ref, load_state(task_ref), att)
        self.assertEqual(diag["branch_decision"], "block_for_owner")
        self.assertEqual(diag["git"]["dirty_paths"], ["src/wip.txt"])
        self.assertEqual(diag["git"]["new_commits"], [sha])
        self.assertEqual(diag["phase_checks"]["missing"], ["test -f src/a.py"])
        self.assertTrue(any("src/wip.txt" in opt for opt in diag["owner_options"]))

        fake_codex, marker = self._never_called_codex("codex-dirty")
        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=15.0))

        self.assertFalse(marker.exists(), "implementer must not be relaunched on dirty worktree")
        self.assertEqual(res["outcome"], "failed")
        self.assertEqual(res["state"], "blocked")
        self.assertIn("src/wip.txt", res["error"])
        self.assertEqual(dirty_file.read_text(encoding="utf-8"), "do not lose me\n")
        self.assertEqual(load_state(task_ref)["plan"]["phases"][0]["status"], "in progress")
        self.assertTrue(read_run_status_record(task_ref)["inspection"]["owner_options"])

    def test_out_of_territory_commit_blocks_and_exposes_grant_option_build_recovery_evidence(self) -> None:
        task_ref, tree, base = self._make_build_task("t-out-terr")
        _commit_file(tree, "src/a.py", "A = 1\n", "feat: commit a")
        sha2 = _commit_file(tree, "src/outside.py", "OUT = 1\n", "feat: touched outside territory")
        att = self._insert_dead_phase_attempt(task_ref, base, status="failed", result_head=sha2)

        diag = inspect_attempt_recovery(task_ref, load_state(task_ref), att)
        self.assertEqual(diag["branch_decision"], "block_for_owner")
        self.assertEqual(diag["git"]["out_of_territory_files"], ["src/outside.py"])
        self.assertTrue(any("runweld build grant 1 src/outside.py" in opt for opt in diag["owner_options"]))

        fake_codex, marker = self._never_called_codex("codex-out-terr")
        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=15.0))

        self.assertFalse(marker.exists())
        self.assertEqual(res["outcome"], "failed")
        self.assertIn("src/outside.py", res["error"])
        self.assertEqual(head_sha(tree), sha2)

    def test_foreign_head_rewrite_and_external_post_timeout_commit_block_build_recovery_evidence(self) -> None:
        task_ref, tree, base = self._make_build_task("t-foreign-head")
        sha1 = _commit_file(tree, "src/a.py", "A = 1\n", "feat: worker commit")
        sha2 = _commit_file(tree, "src/a.py", "A = 2\n", "external commit after timeout")
        att = self._insert_dead_phase_attempt(task_ref, base, status="failed", result_head=sha1)

        diag_ext = inspect_attempt_recovery(task_ref, load_state(task_ref), att)
        self.assertEqual(diag_ext["branch_decision"], "block_for_owner")
        self.assertTrue(any("HEAD changed externally" in r for r in diag_ext["block_reasons"]))
        self.assertEqual(head_sha(tree), sha2)

        _git(tree, "reset", "--hard", base)
        _git(tree, "commit", "--amend", "-m", "rewritten base commit")
        diag_rewritten = inspect_attempt_recovery(task_ref, load_state(task_ref), att)
        self.assertEqual(diag_rewritten["branch_decision"], "block_for_owner")
        self.assertTrue(diag_rewritten["git"]["head_rewritten"])
        self.assertFalse(diag_rewritten["git"]["before_is_ancestor"])

    def test_explicit_user_stop_never_auto_recovers_committed_work_build_recovery_evidence(self) -> None:
        task_ref, tree, base = self._make_build_task("t-user-stop")
        sha = _commit_file(tree, "src/a.py", "A = 1\n", "feat: committed before user stop")
        att = self._insert_dead_phase_attempt(
            task_ref,
            base,
            status="stopped",
            error="stopped by user",
            result_head="",
        )

        diag = inspect_attempt_recovery(task_ref, load_state(task_ref), att)
        self.assertTrue(diag["explicit_user_stop"])
        self.assertEqual(diag["branch_decision"], "block_for_owner")
        self.assertEqual(diag["git"]["new_commits"], [sha])
        self.assertTrue(any("explicitly stopped by user" in r for r in diag["block_reasons"]))

        fake_codex, marker = self._never_called_codex("codex-user-stop")
        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=15.0))

        self.assertFalse(marker.exists())
        self.assertEqual(res["outcome"], "failed")
        self.assertEqual(res["state"], "blocked")
        self.assertEqual(load_state(task_ref)["plan"]["phases"][0]["status"], "in progress")
        self.assertEqual(head_sha(tree), sha)
        self.assertTrue(res["diagnostics"]["explicit_user_stop"])
        self.assertTrue(res["owner_options"])

    def test_empty_phase_checks_on_timeout_blocks_for_owner_and_preserves_commits(self) -> None:
        task_ref, tree, base = self._make_build_task("t-no-preconfig-checks", phase_checks={})
        sha = _commit_file(tree, "src/a.py", "A = 1\n", "feat: commit before timeout")
        att = self._insert_dead_phase_attempt(task_ref, base, status="failed", result_head=sha)

        diag = inspect_attempt_recovery(task_ref, load_state(task_ref), att)
        self.assertEqual(diag["branch_decision"], "block_for_owner")
        self.assertEqual(diag["git"]["new_commits"], [sha])
        self.assertEqual(diag["phase_checks"]["assigned"], [])
        self.assertTrue(
            any("no pre-configured local checks for automatic timeout recovery" in r for r in diag["block_reasons"]),
            diag["block_reasons"],
        )

        fake_codex, marker = self._never_called_codex("codex-no-preconfig")
        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)}, max_parallel_phases=1)
        res = asyncio.run(asyncio.wait_for(orch.drive_task(task_ref), timeout=15.0))

        self.assertFalse(marker.exists(), "implementer must not be relaunched when commits exist without pre-configured checks")
        self.assertEqual(res["outcome"], "failed")
        self.assertEqual(res["state"], "blocked")
        self.assertIn("pre-configured local checks", res["error"])
        self.assertEqual(head_sha(tree), sha)
        self.assertEqual(load_state(task_ref)["plan"]["phases"][0]["status"], "in progress")


if __name__ == "__main__":
    unittest.main()
