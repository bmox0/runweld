"""CLI/engine tests for asynchronous final report generation, isolation, retry, and no_tools."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import signal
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
    verification_steps,
    write_run_contract,
)

from runweld.engine.worker import _pending_result
from runweld.factory.config import write_local_secrets
from runweld.runners.agy import AgyRunner
from runweld.runners.base import RunRequest
from runweld.runners.opencode import opencode_config_json
from runweld.state import db, store
from runweld.state.repos.resource_slots import slot_snapshot

# Minimal valid 1x1 PNG
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


FAKE_REPORTER_CODEX = f"#!{sys.executable}\n" + r'''
import json, os, pathlib, sys, time

if "--version" in sys.argv:
    print("codex 0.1.0")
    sys.exit(0)

prompt = sys.stdin.read()
out_path = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("-o", "--output-last-message")), None)
model = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == "-m"), "")

ctrl_dir = pathlib.Path(os.environ["RUNWELD_STATE_DIR"]) / "fake-reporter-ctrl"
ctrl_dir.mkdir(parents=True, exist_ok=True)

# Record invocation metadata for assertions
call_record = {
    "model": model,
    "cwd": str(pathlib.Path.cwd().resolve()),
    "argv": sys.argv[1:],
    "has_secret": bool(os.environ.get("PROJECT_SECRET_TOKEN")),
    "has_worktree_env": bool(os.environ.get("RUNWELD_WORKTREE")),
    "is_git_repo": (pathlib.Path.cwd() / ".git").exists(),
    "prompt_has_correction": "Validation errors to fix" in prompt or "outside the candidate set" in prompt,
    "prompt_has_limits": all(
        tok in prompt for tok in ("Build Report", "600", "400", "240", "500")
    ),
    "prompt_has_patch_key": '"patch":' in prompt,
    "prompt_has_files_meta": '"files":' in prompt and '"additions":' in prompt and '"binary":' in prompt,
    "prompt_has_kind_meta": '"kind":' in prompt,
    "prompt_has_proto_kind": '"kind": "prototype"' in prompt,
    "prompt_has_final_kind": '"kind": "final"' in prompt,
    "prompt_len": len(prompt),
}
with (ctrl_dir / "calls.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(call_record) + "\n")

# Optional hold gate so tests can inspect running state, coalesce duplicates, and restart daemon mid-flight
hold_file = ctrl_dir / "hold"
if hold_file.exists():
    (ctrl_dir / "entered_hold").write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 25.0
    while hold_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)

mode_file = ctrl_dir / "mode"
mode = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "ok"

def emit_codex(text: str):
    if out_path:
        pathlib.Path(out_path).write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": "thr-rep-1"}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 120, "cached_input_tokens": 50}}), flush=True)

if mode == "provider_fail":
    print(json.dumps({"type": "error", "message": "simulated upstream rate limit"}), flush=True)
    sys.exit(1)

valid_shot_ids = []
shot_id_file = ctrl_dir / "shot_id"
if shot_id_file.exists():
    raw_ids = shot_id_file.read_text(encoding="utf-8").strip()
    if raw_ids:
        valid_shot_ids = [s.strip() for s in raw_ids.split(",") if s.strip()]

if mode == "bad_once" and not call_record["prompt_has_correction"]:
    narrative = {
        "summary": "Task closed with an invalid screenshot selection on first try.",
        "scope_note": None,
        "changes_narrative": "Implemented the planned change.",
        "screenshots": [{"id": "invented-shot-999", "caption": "Bogus screenshot"}],
        "screenshots_note": None,
        "decisions_and_rounds_narrative": "No follow-up rounds were needed.",
        "limitations_summary": "No remaining limitations.",
        "caveats": [],
    }
elif mode == "bullet_wall_once" and not call_record["prompt_has_correction"]:
    narrative = {
        "summary": "Task closed cleanly with a bullet-list dump in changes_narrative.",
        "scope_note": None,
        "changes_narrative": "- Phase 1: added file\n- Phase 2: verified everything",
        "screenshots": [],
        "screenshots_note": None,
        "decisions_and_rounds_narrative": None,
        "limitations_summary": None,
        "caveats": [],
    }
elif mode == "always_bad":
    narrative = {
        "summary": "Contains a forbidden local path /Users/someone/secret/file.py.",
        "scope_note": None,
        "changes_narrative": "Implemented the planned change.",
        "screenshots": [{"id": "invented-shot-999", "caption": "Still bogus"}],
        "screenshots_note": None,
        "decisions_and_rounds_narrative": "No follow-up rounds were needed.",
        "limitations_summary": "No remaining limitations.",
        "caveats": [],
    }
else:
    shots = [
        {"id": sid, "caption": f"Verified screenshot {sid}"}
        for sid in valid_shot_ids
    ]
    narrative = {
        "summary": "The task completed and was verified cleanly. All recorded evidence is summarized below.",
        "scope_note": None,
        "changes_narrative": "Delivered the recorded implementation changes.",
        "screenshots": shots,
        "screenshots_note": None if shots else "No screenshots were captured for this task.",
        "decisions_and_rounds_narrative": "No additional rounds were required.",
        "limitations_summary": "No remaining limitations recorded.",
        "caveats": [],
    }

emit_codex("```json\n" + json.dumps(narrative) + "\n```")
'''


class FinalReportEngineTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_tempdir, td)
        self.root = Path(td.name)
        self.state = init_state_env(self.root)
        self.bin_dir = self.root / "fake-bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.fake_codex = self.bin_dir / "codex"
        self.fake_codex.write_text(FAKE_REPORTER_CODEX, encoding="utf-8")
        self.fake_codex.chmod(0o755)
        self.ctrl_dir = self.state / "fake-reporter-ctrl"
        self.ctrl_dir.mkdir(parents=True, exist_ok=True)

        env_patch = patch.dict(
            os.environ,
            {
                "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
                "RUNWELD_HC_BIN": str(FAKE_HC_PATH),
                "RUNWELD_HERDR_BIN": str(DISABLED_HERDR_PATH),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("RUNWELD_DISABLE_FINAL_REPORT_WAKE", None)

        self.repo = make_repo(self.root, "app")
        onboard_repo(self.repo, state_dir=self.state)
        self.pref = db.get_project_by_checkout(self.repo)
        assert self.pref is not None
        write_local_secrets(self.pref, env={"PROJECT_SECRET_TOKEN": "super-secret-value"})

        self.addCleanup(self._cleanup_runtime)

    def _cleanup_runtime(self):
        try:
            (self.ctrl_dir / "hold").unlink(missing_ok=True)
        except OSError:
            pass
        self.cli("daemon", "stop", check=False)
        hc_dir = self.state / "fake-hc"
        if hc_dir.is_dir():
            deadline = time.monotonic() + 3.0
            signaled = False
            while time.monotonic() < deadline:
                live_pids = []
                pending_exit = False
                for meta_path in list(hc_dir.glob("t*.json")):
                    if meta_path.with_suffix(".exit").exists():
                        continue
                    pending_exit = True
                    try:
                        pid = int(json.loads(meta_path.read_text(encoding="utf-8")).get("pid") or 0)
                    except (OSError, ValueError, TypeError):
                        continue
                    if pid > 0:
                        live_pids.append(pid)
                if not pending_exit:
                    break
                if live_pids and not signaled and time.monotonic() > deadline - 2.4:
                    signaled = True
                    for pid in live_pids:
                        try:
                            os.kill(pid, signal.SIGTERM)
                        except OSError:
                            pass
                time.sleep(0.05)
            for meta_path in list(hc_dir.glob("t*.json")):
                if meta_path.with_suffix(".exit").exists():
                    continue
                try:
                    pid = int(json.loads(meta_path.read_text(encoding="utf-8")).get("pid") or 0)
                except (OSError, ValueError, TypeError):
                    continue
                if pid > 0:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass

    def _cleanup_tempdir(self, td):
        for attempt in range(10):
            try:
                td.cleanup()
                return
            except OSError:
                if attempt == 9:
                    raise
                time.sleep(0.05)

    def cli(self, *args, env=None, check=True, cwd=None):
        merged = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "RUNWELD_HC_BIN": str(FAKE_HC_PATH),
            "RUNWELD_HERDR_BIN": str(DISABLED_HERDR_PATH),
        }
        if env:
            merged.update(env)
        return run_cli(list(args), cwd=cwd or self.repo, state_dir=self.state, env=merged, check=check)

    def wait_for(self, predicate, msg, timeout=15.0, tref=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            val = predicate()
            if val:
                return val
            time.sleep(0.05)
        extra = ""
        if tref is not None:
            meta = db.get_final_report_meta(tref.pk)
            logp = tref.task_dir / "logs" / "final-report.log"
            dlogp = self.state / "run-daemon.log"
            extra = (
                f"\nmeta={meta}"
                f"\nfinal-report.log={logp.read_text() if logp.is_file() else '(none)'}"
                f"\nrun-daemon.log={dlogp.read_text() if dlogp.is_file() else '(none)'}"
            )
        self.fail(msg + extra)

    def _read_calls(self):
        p = self.ctrl_dir / "calls.jsonl"
        if not p.is_file():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _clear_calls(self):
        (self.ctrl_dir / "calls.jsonl").unlink(missing_ok=True)

    def _advance_to_finish(self, task_id: str, *, finish_how: str = "ff-only", add_screenshot: bool = False):
        self.cli("task", "start", task_id, "--goal", f"Ship {task_id}", "--finish-how", finish_how)
        tref, st = db.get_task(self.pref.id, task_id)
        complete_clarify(task_id, result="Agreed fixture outcome", cwd=self.repo, state_dir=self.state)
        self.cli("prototype", "skip", task_id, "--by", "Tester", "--words", "Proceed")
        self.cli("plan", "start", task_id)
        (tref.task_dir / "plan.md").write_text(
            f"# Plan {task_id}\n\n## Phases\n\n"
            f"### Phase 1: Add {task_id}\nTerritory: src/{task_id}.txt\nWaits: none\n\n"
            "## Done\n\n1. File exists — scripts/check\n",
            encoding="utf-8",
        )
        (tref.task_dir / "summary.md").write_text(f"Summary for {task_id}\n", encoding="utf-8")
        write_run_contract(tref.task_dir, phase_checks={1: [f"test -s src/{task_id}.txt"]})
        self.cli("plan", "compile", task_id)
        satisfy_baseline(task_id, cwd=self.repo, state_dir=self.state)
        rev = json.loads(self.cli("plan", "review", task_id, "--json").stdout)["revision"]
        self.cli("plan", "approve", task_id, "--revision", rev, "--by", "Tester", "--words", "Proceed")

        wt = tref.worktree
        self.cli("build", "start", task_id)
        self.cli("build", "phase", "start", "1", task_id)
        (wt / "src").mkdir(exist_ok=True)
        (wt / "src" / f"{task_id}.txt").write_text(f"{task_id}\n", encoding="utf-8")
        git_run(["add", f"src/{task_id}.txt"], cwd=wt)
        git_run(["commit", "-m", f"feat: add {task_id}"], cwd=wt)
        sha = git_run(["rev-parse", "HEAD"], cwd=wt).strip()
        self.cli(
            "build",
            "phase",
            "report",
            "1",
            task_id,
            "--became",
            "Added file",
            "--commit",
            sha,
            "--check",
            f"test -s src/{task_id}.txt",
            "passed",
        )
        self.cli("build", "phase", "done", "1", task_id)

        self.cli("review", "start", task_id)
        base_sha = st["base"]
        self.cli("review", "checks", "record", task_id, "--cmd", "scripts/check", "--exit", "0", "--head", sha)
        self.cli("review", "checks", "record", task_id, "--cmd", "scripts/test", "--exit", "0", "--head", sha)
        self.cli("review", "complete", task_id, "--assignment", "cycle-1-initial", "--range", f"{base_sha}..{sha}")
        if add_screenshot:
            cap_path = tref.task_dir / "artifacts" / "case-1.png"
            cap_path.parent.mkdir(parents=True, exist_ok=True)
            cap_path.write_bytes(PNG_1X1)
        else:
            cap_path = tref.task_dir / "artifacts" / "case-1.log"
            cap_path.parent.mkdir(parents=True, exist_ok=True)
            cap_path.write_text("ok\n", encoding="utf-8")
        steps = verification_steps(tref.task_dir, 1, run=store.load_state(tref)["run"], capture=cap_path)
        self.cli(
            "review",
            "verify",
            "result",
            task_id,
            "--cycle",
            "1",
            "--head",
            sha,
            "--case",
            "1",
            "--steps-json",
            json.dumps(steps),
        )
        self.cli(
            "judge",
            "verdict",
            "pass",
            task_id,
            "--report",
            "All green",
            "--predicted",
            "pass",
            "--engine",
            "test",
            "--retro",
            "no",
            "--changes-json",
            json.dumps([{"behavior": "Implemented feature", "plan_ref": "Phase 1"}]),
        )
        self.cli("judge", "land", "backup", task_id)
        self.cli("judge", "land", "record", task_id, "--head", sha, "--summary", "Landed")
        self.cli("judge", "land", "verify", task_id)
        self.cli("human-gate", "page", "write", task_id, "--guide", "# Guide\nLooks good.", "--message", f"Merge {task_id}")
        page = json.loads(self.cli("human-gate", "page", "show", task_id, "--json").stdout)
        self.cli("human-gate", "accept", task_id, "--by", "Tester", "--words", "Ship it", "--page-revision", page["revision"])
        return tref

    def test_1_nonblocking_merge_hold_coalesce_restart_and_isolation(self):
        """build#fifo-admission"""
        tref = self._advance_to_finish("t-merge", finish_how="ff-only", add_screenshot=True)
        # Hold the reporter so finish apply must return immediately without waiting
        (self.ctrl_dir / "hold").write_text("1", encoding="utf-8")
        slots_file = self.state / "local" / "resources.toml"
        slots_file.parent.mkdir(exist_ok=True)
        slots_file.write_text("[slots]\nagents = 0\n", encoding="utf-8")

        t0 = time.monotonic()
        res = json.loads(self.cli("finish", "apply", "t-merge", "--json").stdout)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 10.0, "finish apply must not block on reporter")
        self.assertEqual(res["status"], "merged")
        self.assertTrue((tref.task_dir / "report.md").is_file())
        self.assertFalse(tref.worktree.exists(), "cleanup should proceed independently")
        queued = self.wait_for(lambda: slot_snapshot()["tasks"].get(tref.pk), "Reporter never entered agent queue")
        self.assertEqual(queued[0]["role"], "reporter")
        self.assertEqual(db.get_final_report_meta(tref.pk)["status"], "pending")
        self.assertFalse(any(row["role"] == "reporter" for row in db.list_attempts(tref.pk)))
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET updated_at = '2000-01-01T00:00:00Z' WHERE pk = ?", (tref.pk,))
        self.assertFalse(
            list((tref.task_dir / "logs").glob("reporter-*")),
            "Reporter creates its isolated directory only after admission",
        )
        pruned = json.loads(self.cli("prune", "--days", "1", "--json").stdout)
        self.assertFalse(pruned["pruned"], "the authorized queued Reporter protects its task logs")
        self.assertEqual(json.loads(self.cli("next", "t-merge", "--json").stdout)["state"], "completed")
        slots_file.unlink()

        # Wait until worker is confirmed live -> status transitions to running
        self.wait_for(
            lambda: (db.get_final_report_meta(tref.pk) or {}).get("status") == "running",
            "expected final report status to reach running after worker confirmation",
        )
        self.wait_for(lambda: (self.ctrl_dir / "entered_hold").exists(), "reporter never entered hold")

        # Repeat finish report while running -> must coalesce without launching a second worker
        dup = json.loads(self.cli("finish", "report", "t-merge", "--json").stdout)
        self.assertTrue(dup.get("coalesced"))
        self.assertEqual(dup["status"], "running")

        # Restart daemon mid-flight while worker is live
        self.cli("daemon", "stop")
        self.cli("daemon", "start")

        # Select the real candidate ID and release the held worker
        cands = db.list_final_report_candidates(tref.pk, include_data=False)
        self.assertEqual(len(cands), 1)
        (self.ctrl_dir / "shot_id").write_text(cands[0]["id"], encoding="utf-8")
        (self.ctrl_dir / "hold").unlink()

        meta = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" else None,
            "expected final report to become ready after daemon restart and release",
        )
        self.assertEqual(meta["mode"], "agent")
        phases = db.get_final_report_record(tref.pk)["recorded_facts"]["phases"]
        self.assertEqual(phases[0]["waits"], [])
        ready = json.loads((tref.task_dir / "final-report.json").read_text(encoding="utf-8"))
        self.assertEqual(ready["sections"][2]["title"], "Build Report")
        self.assertEqual(ready["sections"][2]["phases"], phases)
        self.assertEqual(ready["title"], "Ship t-merge")
        # Full commit patches are retained in final-report.json even though omitted from Reporter prompt
        ready_commits = ready["sections"][2]["commits"]
        self.assertTrue(ready_commits and ready_commits[0]["files"], ready_commits)
        self.assertIn("+t-merge", ready_commits[0]["files"][0]["patch"] or "")

        # Only ONE reporter invocation happened despite duplicate request + daemon restart
        calls = self._read_calls()
        self.assertEqual(len(calls), 1, f"expected 1 reporter call, got {calls}")
        self.assertFalse(calls[0]["has_secret"], "project credentials must not leak to reporter")
        self.assertFalse(calls[0]["has_worktree_env"], "RUNWELD_WORKTREE must not be passed to reporter")
        self.assertFalse(calls[0]["is_git_repo"], "reporter cwd must not be a git repo")
        self.assertTrue(calls[0]["prompt_has_limits"], "reporter prompt must declare format/length limits upfront")
        self.assertTrue(calls[0]["prompt_has_files_meta"], "reporter prompt must retain commit file metadata")
        self.assertFalse(calls[0]["prompt_has_patch_key"], "reporter prompt must omit raw files[].patch bodies")

        # Strict offline check passes
        chk = json.loads(self.cli("finish", "report", "check", "t-merge", "--json").stdout)
        self.assertTrue(chk["valid"], chk)

        # D1: completed reporter attempt must have applied_at set so _pending_result is False
        with db.connect() as conn:
            rep_rows = conn.execute(
                "SELECT * FROM task_attempts WHERE task_pk = ? AND role = 'reporter' AND status = 'done'",
                (tref.pk,),
            ).fetchall()
        self.assertEqual(len(rep_rows), 1, f"expected 1 done reporter attempt, got {len(rep_rows)}")
        self.assertTrue(
            bool((rep_rows[0]["applied_at"] or "").strip()),
            f"expected applied_at to be populated on done reporter attempt, got {rep_rows[0]['applied_at']!r}",
        )
        self.assertFalse(
            _pending_result(tref, rep_rows[0]),
            "completed reporter attempt must not remain pending for cleanup",
        )

    def test_2_hc_offline_at_merge_and_retry_without_workspace(self):
        tref = self._advance_to_finish("t-offline", finish_how="ff-only")
        self.cli("daemon", "stop")
        with store.mutate_state(tref) as st:
            st["plan"]["phases"][0].pop("waits")

        res = json.loads(
            self.cli("finish", "apply", "t-offline", "--json", env={"RUNWELD_TEST_HC_OFFLINE": "1"}).stdout
        )
        self.assertEqual(res["status"], "merged")
        self.assertTrue((tref.task_dir / "report.md").is_file())

        meta = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "failed" else None,
            "expected report to fail visibly when hc is offline",
        )
        self.assertIn("finish report", meta["error"] or "")
        legacy_phases = db.get_final_report_record(tref.pk)["recorded_facts"]["phases"]
        self.assertTrue(legacy_phases)
        self.assertTrue(all("waits" not in phase for phase in legacy_phases))
        with store.mutate_state(tref) as st:
            st["plan"]["phases"][0]["waits"] = []

        # Delete briefs and logs too (worktree and branch already gone)
        shutil.rmtree(tref.task_dir / "briefs", ignore_errors=True)
        shutil.rmtree(tref.task_dir / "logs", ignore_errors=True)

        # Restart daemon with hc restored and retry
        self.cli("daemon", "stop")
        self._clear_calls()
        retry = json.loads(self.cli("finish", "report", "t-offline", "--json").stdout)
        self.assertEqual(retry["status"], "pending")

        meta2 = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" else None,
            "expected retry to produce ready report without workspace/briefs/logs",
        )
        self.assertEqual(meta2["mode"], "agent")
        doc = json.loads((tref.task_dir / "final-report.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["sections"][2]["phases"], legacy_phases)
        # Reporter attempts must not inflate completed run's stats
        stats_sec = doc["sections"][8]
        self.assertEqual(stats_sec["counts"]["attempts"], 0)
        self.assertEqual(stats_sec["tokens"]["total"], 0)

        self.cli("finish", "cleanup", "t-offline", "--json")
        refreshed = json.loads((tref.task_dir / "final-report.json").read_text(encoding="utf-8"))
        self.assertEqual(refreshed["revision"], doc["revision"] + 1)
        self.assertEqual(refreshed["sections"][2]["phases"], legacy_phases)
        chk = json.loads(self.cli("finish", "report", "check", "t-offline", "--json").stdout)
        self.assertTrue(chk["valid"], chk)

    def test_3_correction_turn_and_bounded_failure(self):
        tref = self._advance_to_finish("t-corr", finish_how="ff-only", add_screenshot=True)
        (self.ctrl_dir / "mode").write_text("bad_once", encoding="utf-8")
        self._clear_calls()

        self.cli("finish", "apply", "t-corr", "--json")
        meta = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" else None,
            "expected bad_once to succeed on correction turn",
        )
        self.assertEqual(meta["mode"], "agent")
        calls = self._read_calls()
        self.assertEqual(len(calls), 2, f"expected 2 calls (initial + 1 correction), got {len(calls)}")
        self.assertTrue(calls[1]["prompt_has_correction"])

        # Now test persistently invalid output -> bounded failure after 2 turns
        (self.ctrl_dir / "mode").write_text("always_bad", encoding="utf-8")
        self._clear_calls()
        self.cli("finish", "report", "t-corr", "--json")
        meta_fail = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "failed" else None,
            "expected always_bad to fail visibly after bounded correction",
        )
        self.assertIn("finish report", meta_fail["error"] or "")
        self.assertEqual(len(self._read_calls()), 2)

        # Bullet-wall changes_narrative triggers repair and succeeds with Build Report
        (self.ctrl_dir / "mode").write_text("bullet_wall_once", encoding="utf-8")
        self._clear_calls()
        self.cli("finish", "report", "t-corr", "--json")
        meta_bw = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" else None,
            "expected bullet_wall_once to repair to ready",
            tref=tref,
        )
        self.assertEqual(meta_bw["mode"], "agent")
        bw_calls = self._read_calls()
        self.assertEqual(len(bw_calls), 2, f"expected 2 calls for bullet-wall repair, got {bw_calls}")
        self.assertTrue(bw_calls[1]["prompt_has_correction"])
        bw_doc = json.loads((tref.task_dir / "final-report.json").read_text(encoding="utf-8"))
        self.assertEqual(bw_doc["sections"][2]["title"], "Build Report")

    def test_4_generation_rejected_for_active_and_cancelled_tasks(self):
        self.cli("task", "start", "t-act", "--goal", "Active task")
        proc = self.cli("finish", "report", "t-act", "--json", check=False)
        self.assertNotEqual(proc.returncode, 0)

        # Cancel at prototype (deterministic ready)
        complete_clarify("t-act", result="Agreed fixture outcome", cwd=self.repo, state_dir=self.state)
        self.cli("task", "cancel", "t-act", "--by", "Tester", "--reason", "No longer needed")
        tref, _ = db.get_task(self.pref.id, "t-act")
        self.assertEqual(db.get_final_report_meta(tref.pk)["mode"], "deterministic")

        before = db.get_final_report_meta(tref.pk)
        proc = self.cli("finish", "report", "t-act", "--json", check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(db.get_final_report_meta(tref.pk), before)
        self.assertEqual(self._read_calls(), [])
        doc = json.loads((tref.task_dir / "final-report.json").read_text(encoding="utf-8"))
        integ = doc["sections"][7]
        self.assertEqual(integ["outcome"], "cancelled")
        self.assertEqual(integ["stage"], "prototype")
        self.assertEqual(integ["by"], "Tester")
        self.assertEqual(integ["reason"], "No longer needed")

    def test_5_frozen_executor_override_and_merge_request_flow(self):
        # Start a merge-request task, override [executors.reporter] in run.toml before plan approve
        self.cli("task", "start", "t-mr", "--goal", "Ship via PR", "--finish-how", "merge-request")
        tref, st = db.get_task(self.pref.id, "t-mr")
        run_toml = tref.task_dir / "run.toml"
        run_toml.write_text(
            run_toml.read_text(encoding="utf-8")
            + '\n[executors.reporter]\nprovider = "codex"\nmodel = "frozen-reporter-model"\n',
            encoding="utf-8",
        )
        complete_clarify("t-mr", result="Agreed fixture outcome", cwd=self.repo, state_dir=self.state)
        self.cli("prototype", "skip", "t-mr", "--by", "Tester", "--words", "Proceed")
        self.cli("plan", "start", "t-mr")
        (tref.task_dir / "plan.md").write_text(
            "# Plan t-mr\n\n## Phases\n\n"
            "### Phase 1: Add mr\nTerritory: src/mr.txt\nWaits: none\n\n"
            "## Done\n\n1. File exists — scripts/check\n",
            encoding="utf-8",
        )
        (tref.task_dir / "summary.md").write_text("Summary for t-mr\n", encoding="utf-8")
        write_run_contract(tref.task_dir, phase_checks={1: ["test -s src/mr.txt"]})
        self.cli("plan", "compile", "t-mr")
        satisfy_baseline("t-mr", cwd=self.repo, state_dir=self.state)
        rev = json.loads(self.cli("plan", "review", "t-mr", "--json").stdout)["revision"]
        self.cli("plan", "approve", "t-mr", "--revision", rev, "--by", "Tester", "--words", "Proceed")

        # Change factory.toml AFTER freeze -> frozen task override must win
        factory_toml = self.pref.factory.root / "factory.toml"
        factory_toml.write_text(
            factory_toml.read_text(encoding="utf-8").replace("gpt-5-mini", "changed-factory-model"),
            encoding="utf-8",
        )

        wt = tref.worktree
        self.cli("build", "start", "t-mr")
        self.cli("build", "phase", "start", "1", "t-mr")
        (wt / "src").mkdir(exist_ok=True)
        (wt / "src" / "mr.txt").write_text("mr\n", encoding="utf-8")
        git_run(["add", "src/mr.txt"], cwd=wt)
        git_run(["commit", "-m", "feat: add mr"], cwd=wt)
        sha = git_run(["rev-parse", "HEAD"], cwd=wt).strip()
        self.cli(
            "build",
            "phase",
            "report",
            "1",
            "t-mr",
            "--became",
            "Added mr",
            "--commit",
            sha,
            "--check",
            "test -s src/mr.txt",
            "passed",
        )
        self.cli("build", "phase", "done", "1", "t-mr")
        self.cli("review", "start", "t-mr")
        self.cli("review", "checks", "record", "t-mr", "--cmd", "scripts/check", "--exit", "0", "--head", sha)
        self.cli("review", "checks", "record", "t-mr", "--cmd", "scripts/test", "--exit", "0", "--head", sha)
        self.cli("review", "complete", "t-mr", "--assignment", "cycle-1-initial", "--range", f"{st['base']}..{sha}")
        cap_mr = tref.task_dir / "artifacts" / "mr-case-1.log"
        cap_mr.parent.mkdir(parents=True, exist_ok=True)
        cap_mr.write_text("ok\n", encoding="utf-8")
        steps = verification_steps(tref.task_dir, 1, run=store.load_state(tref)["run"], capture=cap_mr)
        self.cli(
            "review",
            "verify",
            "result",
            "t-mr",
            "--cycle",
            "1",
            "--head",
            sha,
            "--case",
            "1",
            "--steps-json",
            json.dumps(steps),
        )
        self.cli(
            "judge",
            "verdict",
            "pass",
            "t-mr",
            "--report",
            "All green",
            "--predicted",
            "pass",
            "--engine",
            "test",
            "--retro",
            "no",
            "--changes-json",
            json.dumps([{"behavior": "Added mr file", "plan_ref": "Phase 1"}]),
        )
        self.cli("judge", "land", "backup", "t-mr")
        self.cli("judge", "land", "record", "t-mr", "--head", sha, "--summary", "Landed")
        self.cli("judge", "land", "verify", "t-mr")
        self.cli("human-gate", "page", "write", "t-mr", "--guide", "# Guide\nPR ready.", "--message", "PR t-mr")
        page = json.loads(self.cli("human-gate", "page", "show", "t-mr", "--json").stdout)
        self.cli("human-gate", "accept", "t-mr", "--by", "Tester", "--words", "Ship it", "--page-revision", page["revision"])

        # finish apply (merge-request instructions) and finish link must create NO report job
        self._clear_calls()
        self.cli("finish", "apply", "t-mr", "--json")
        self.assertIsNone(db.get_final_report_meta(tref.pk))
        self.cli("finish", "link", "https://example.invalid/pr/42", "t-mr", "--json")
        self.assertIsNone(db.get_final_report_meta(tref.pk))

        # finish confirm triggers ONE report using the frozen model
        (self.ctrl_dir / "mode").write_text("ok", encoding="utf-8")
        self.cli("finish", "confirm", "t-mr", "--json")
        self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" else None,
            "expected finish confirm to generate ready report",
            tref=tref,
        )
        calls = self._read_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], "frozen-reporter-model")

        # Manual retry also uses frozen model
        self._clear_calls()
        self.cli("finish", "report", "t-mr", "--json")
        self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" and m["revision"] >= 4 else None,
            "expected retry to generate ready report",
            tref=tref,
        )
        calls2 = self._read_calls()
        self.assertEqual(len(calls2), 1)
        self.assertEqual(calls2[0]["model"], "frozen-reporter-model")

    def test_6_no_tools_enforcement_in_runners(self):
        cfg = json.loads(opencode_config_json(True, no_tools=True))
        self.assertEqual(cfg["permission"]["*"], "deny")
        self.assertEqual(cfg["permission"]["read"], "deny")
        self.assertEqual(cfg["permission"]["bash"], {"*": "deny"})

        fake_agy = self.bin_dir / "fake-agy-notools"
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            + r'''import json, sys
def send(o): sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    if not line.strip(): continue
    m = json.loads(line)
    meth = m.get("method"); mid = m.get("id")
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif meth == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1", "models": {"availableModels": []}}})
    elif meth == "session/prompt":
        send({"jsonrpc": "2.0", "id": 99, "method": "session/request_permission", "params": {
            "toolCall": {"toolCallId": "t1", "name": "read_file", "kind": "read", "rawInput": {"Path": "README.md"}},
            "options": [{"kind": "allow_once", "optionId": "allow"}, {"kind": "reject_once", "optionId": "reject"}],
        }})
        resp = json.loads(sys.stdin.readline())
        opt = ((resp.get("result") or {}).get("outcome") or {}).get("optionId")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": f"perm={opt}"},
        }}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {}}})
''',
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        res = asyncio.run(
            AgyRunner().run(
                RunRequest(prompt="test", cwd=self.root, read_only=True, no_tools=True, binary_override=str(fake_agy))
            )
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.text, "perm=reject")

    def test_7_prototype_and_final_screenshot_propagation_and_retry(self):
        tref = self._advance_to_finish("t-proto", finish_how="ff-only", add_screenshot=True)
        proto_dir = tref.task_dir / "artifacts" / "prototypes"
        proto_dir.mkdir(parents=True, exist_ok=True)
        proto_png = proto_dir / "agreed-ui.png"
        proto_png.write_bytes(PNG_1X1)
        (proto_dir / "preview.html").write_text("<html>preview</html>", encoding="utf-8")

        # Fail the first generation attempt, then retry after worktree cleanup
        (self.ctrl_dir / "mode").write_text("provider_fail", encoding="utf-8")
        self._clear_calls()
        res = json.loads(self.cli("finish", "apply", "t-proto", "--json").stdout)
        self.assertEqual(res["status"], "merged")
        self.assertFalse(tref.worktree.exists())

        self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "failed" else None,
            "expected first reporter attempt to fail cleanly",
            tref=tref,
        )

        cands = db.list_final_report_candidates(tref.pk, include_data=True)
        by_name = {c["name"]: c for c in cands}
        self.assertIn("case-1.png", by_name)
        self.assertIn("agreed-ui.png", by_name)
        self.assertNotIn("preview.html", by_name)
        self.assertEqual(by_name["case-1.png"]["kind"], "final")
        self.assertEqual(by_name["agreed-ui.png"]["kind"], "prototype")

        # Retry with Reporter selecting both final and prototype candidates
        (self.ctrl_dir / "mode").write_text("ok", encoding="utf-8")
        (self.ctrl_dir / "shot_id").write_text(
            f"{by_name['case-1.png']['id']},{by_name['agreed-ui.png']['id']}",
            encoding="utf-8",
        )
        self._clear_calls()
        self.cli("finish", "report", "t-proto", "--json")
        meta = self.wait_for(
            lambda: m if (m := db.get_final_report_meta(tref.pk)) and m["status"] == "ready" else None,
            "expected retry to publish ready report with final and prototype screenshots",
            tref=tref,
        )
        self.assertEqual(meta["mode"], "agent")

        calls = self._read_calls()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["prompt_has_kind_meta"])
        self.assertTrue(calls[0]["prompt_has_final_kind"])
        self.assertTrue(calls[0]["prompt_has_proto_kind"])

        doc = json.loads((tref.task_dir / "final-report.json").read_text(encoding="utf-8"))
        shot_items = doc["sections"][3]["items"]
        self.assertEqual(len(shot_items), 2)
        items_by_name = {it["name"]: it for it in shot_items}
        self.assertEqual(items_by_name["case-1.png"]["kind"], "final")
        self.assertEqual(base64.b64decode(items_by_name["case-1.png"]["data_base64"]), PNG_1X1)
        self.assertEqual(items_by_name["agreed-ui.png"]["kind"], "prototype")
        self.assertEqual(base64.b64decode(items_by_name["agreed-ui.png"]["data_base64"]), PNG_1X1)

        chk = json.loads(self.cli("finish", "report", "check", "t-proto", "--json").stdout)
        self.assertTrue(chk["valid"], chk)


if __name__ == "__main__":
    unittest.main()
