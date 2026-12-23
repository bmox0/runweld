"""Behavioral tests for review check fault classification, bounded transient retries, env recovery, and requirement scoping."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import stat
import tempfile
import unittest

from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import write_local_secrets
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.workflow.review import checks_satisfied, open_defects_and_failures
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


def _write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


FAKE_REVIEW_CODEX = r'''
import json, os, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None
prompt = sys.stdin.read()
tdir = Path(os.environ["RUNWELD_TASK_PATH"])
wt = Path(os.environ["RUNWELD_WORKTREE"])
calls_log = tdir / ".fake-codex-calls.jsonl"

def emit(obj, sid):
    text = "```json\n" + json.dumps(obj) + "\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)

if "# Reviewer Brief" in prompt:
    role = "reviewer"
elif "# Judge Brief" in prompt:
    role = "judge"
elif "# Verify Brief" in prompt:
    role = "verifier"
elif "# Fix Brief" in prompt:
    role = "implementer_fix"
elif "# Land Brief" in prompt:
    role = "lander"
else:
    role = "other"

with calls_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"role": role, "prompt": prompt}) + "\n")

if role == "reviewer":
    import re as _re
    reqs = _re.findall(r"`((?:done:\d+|spec:[^`]+))`", prompt)
    seen = []
    for r in reqs:
        if r not in seen:
            seen.append(r)
    cov = [{"req": r, "status": "verified", "evidence": "Verified in diff"} for r in seen]
    emit({"summary": "No code defects found.", "findings": [], "coverage": cov}, "01rev0000-0000-7000-8000-000000000001")
elif role == "judge":
    emit(
        {
            "verdict": "pass",
            "report": "All checks and review passed.",
            "predicted": "pass",
            "retro": "no",
            "engine": "codex",
            "decisions": [],
            "changes": [{"behavior": "Updated app greeting", "plan_ref": "Phase 1"}],
        },
        "01jdg0000-0000-7000-8000-000000000001",
    )
elif role == "lander":
    emit(
        {
            "guide": "# Review Guide\n\n- Check greeting.\n",
            "commits_shaped": True,
            "history_note": None,
            "merge_message": None,
        },
        "01lnd0000-0000-7000-8000-000000000001",
    )
elif role == "verifier":
    artifacts = tdir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    v_counter = tdir / ".v-attempt"
    v_n = (int(v_counter.read_text()) if v_counter.is_file() else 0) + 1
    v_counter.write_text(str(v_n))
    sim_ready = (tdir / ".sim-ready").is_file()
    results = []
    if "### Done #1" in prompt:
        if sim_ready:
            steps = []
            for step in ("setup", "action", "interaction-1", "expected", "cleanup"):
                cap = f"c1-v{v_n}-{step}.log"
                (artifacts / cap).write_text(f"case 1 {step} passed v{v_n}\n", encoding="utf-8")
                steps.append({"step": step, "outcome": "passed", "capture": cap, "detail": f"ok {step}", "mock": None})
            results.append({"case": 1, "steps": steps, "width": None})
        else:
            steps = []
            for step in ("setup", "action", "interaction-1", "expected", "cleanup"):
                if step == "action":
                    steps.append({"step": step, "outcome": "not-reached", "capture": None, "detail": "iOS simulator unavailable", "mock": None})
                else:
                    cap = f"c1-v{v_n}-{step}.log"
                    (artifacts / cap).write_text(f"case 1 {step} v{v_n}\n", encoding="utf-8")
                    steps.append({"step": step, "outcome": "passed", "capture": cap, "detail": f"ok {step}", "mock": None})
            results.append({"case": 1, "steps": steps, "width": None})
    if "### Done #2" in prompt:
        steps = []
        for step in ("setup", "action", "interaction-1", "expected", "cleanup"):
            cap = f"c2-v{v_n}-{step}.log"
            (artifacts / cap).write_text(f"case 2 {step} passed v{v_n}\n", encoding="utf-8")
            steps.append({"step": step, "outcome": "passed", "capture": cap, "detail": f"ok {step}", "mock": None})
        results.append({"case": 2, "steps": steps, "width": None})
    emit({"summary": "Verification completed.", "results": results}, f"01ver0000-0000-7000-8000-{v_n:012d}")
elif role == "implementer_fix":
    emit(
        {
            "status": "blocked",
            "reason": "question",
            "question": "Fixture implementer reached Fix stage",
            "paths": [],
            "partial_became": None,
        },
        "01fix0000-0000-7000-8000-000000000001",
    )
else:
    emit({"summary": "Done."}, "01oth0000-0000-7000-8000-000000000001")
'''


def _setup_review_task(
    tmp: Path,
    state_dir: Path,
    repo: Path,
    task_id: str,
    *,
    full_cmds: list[str],
    req_cmds: list[str],
    commit_change: bool = True,
    with_clean_baseline: bool = True,
    done_line: str = "1. Works — you check",
    requirements: dict[str, str] | None = None,
    verification: dict[int, dict] | None = None,
):
    task = json.loads(
        run_cli(
            ["task", "start", task_id, "--goal", f"Test {task_id}", "--profile", "fixture", "--json"],
            cwd=repo,
            state_dir=state_dir,
            check=True,
        ).stdout
    )
    tree = Path(task["worktree"])
    tdir = Path(task["task_dir"])
    complete_clarify(result=f"Goal for {task_id}", cwd=tree, state_dir=state_dir)
    run_cli(["prototype", "skip", "--by", "Owner", "--words", "skip"], cwd=tree, state_dir=state_dir, check=True)
    (tdir / "plan.md").write_text(
        f"# Plan — {task_id}\n\n"
        "## Phases\n\n"
        "### Phase 1: Update greeting\n"
        "Territory: src/app.py\n"
        "Waits: none\n\n"
        f"## Done\n\n{done_line}\n",
        encoding="utf-8",
    )
    (tdir / "summary.md").write_text("One phase updating src/app.py.\n", encoding="utf-8")
    write_run_contract(
        tdir,
        phase_checks={1: ["test -f src/app.py"]},
        verification=verification,
    )
    if requirements:
        run_path = tdir / "run.toml"
        draft = run_path.read_text(encoding="utf-8")
        req_lines = "".join(f"{k} = {json.dumps(v)}\n" for k, v in requirements.items())
        if "[requirements]\n" in draft:
            draft = draft.replace("[requirements]\n", "[requirements]\n" + req_lines, 1)
        else:
            draft += "\n[requirements]\n" + req_lines
        run_path.write_text(draft, encoding="utf-8")
    run_cli(["plan", "compile"], cwd=tree, state_dir=state_dir, check=True)
    if with_clean_baseline:
        satisfy_baseline(cwd=tree, state_dir=state_dir)
        rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "--revision", rev, "--by", "Owner", "--words", "approved"], cwd=tree, state_dir=state_dir, check=True)
    ref = resolve_task_ref(cwd=tree, task_id=task_id)
    if commit_change:
        (tree / "src" / "app.py").write_text(f"def greet():\n    return {task_id!r}\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree)
        git_run(["commit", "-m", f"feat: {task_id}"], cwd=tree)
    head = git_run(["rev-parse", "HEAD"], cwd=tree)
    with mutate_state(ref) as st:
        st["stage"] = "review"
        st["plan"]["approved"] = st["plan"].get("approved") or {"revision": "test-rev", "by": "Owner", "words": "ok", "at": "2026-12-23T00:00:00Z"}
        st["plan"]["phases"][0]["status"] = "done"
        st["run"]["checks"]["full"] = list(full_cmds)
        st["run"]["checks"]["required"] = list(req_cmds)
        if not with_clean_baseline:
            st["plan"]["baseline"] = None
        st["review"]["cycles"] = [{
            "id": 1,
            "round": None,
            "head": head,
            "checks": [],
            "reviews": [],
            "findings": [],
            "results": [],
            "fixes": [],
        }]
    return ref, tree, tdir, head


class ReviewFaultClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = tempfile.TemporaryDirectory(prefix="rw-fault-cls-")
        self.tmp = Path(self._tmp_ctx.name).resolve()
        self._old_hc = os.environ.get("RUNWELD_HC_BIN")
        self._old_herdr = os.environ.get("RUNWELD_HERDR_BIN")
        os.environ["RUNWELD_HC_BIN"] = str(FAKE_HC_PATH)
        os.environ["RUNWELD_HERDR_BIN"] = str(DISABLED_HERDR_PATH)
        self.state_dir = init_state_env(self.tmp)
        self.repo = make_repo(self.tmp)
        onboard_repo(self.repo, state_dir=self.state_dir)
        self.fake_codex = _write_exec(self.tmp / "fake-codex", FAKE_REVIEW_CODEX)

    def tearDown(self) -> None:
        if self._old_hc is None:
            os.environ.pop("RUNWELD_HC_BIN", None)
        else:
            os.environ["RUNWELD_HC_BIN"] = self._old_hc
        if self._old_herdr is None:
            os.environ.pop("RUNWELD_HERDR_BIN", None)
        else:
            os.environ["RUNWELD_HERDR_BIN"] = self._old_herdr
        self._tmp_ctx.cleanup()

    def _read_codex_calls(self, tdir: Path) -> list[dict]:
        p = tdir / ".fake-codex-calls.jsonl"
        if not p.is_file():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_node_abi_env_error_blocks_without_fix_and_recovers_on_same_head(self) -> None:
        """build#check-fault-classification"""
        env_ok = self.tmp / "node-abi-fixed"
        check_script = _write_exec(
            self.tmp / "check-abi.py",
            f'''
import pathlib, sys
if pathlib.Path({str(env_ok)!r}).exists():
    print("All tests passed")
    sys.exit(0)
sys.stderr.write(
    "Error: The module '/app/node_modules/better-sqlite3/build/Release/better_sqlite3.node'\\n"
    "was compiled against a different Node.js version using\\n"
    "NODE_MODULE_VERSION 115. This version of Node.js requires\\n"
    "NODE_MODULE_VERSION 127.\\n"
    "code: 'ERR_DLOPEN_FAILED'\\n"
)
sys.exit(1)
''',
        )
        cmd = f"python3 {shlex.quote(str(check_script))}"
        ref, tree, tdir, head = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "env-abi", full_cmds=[cmd], req_cmds=[cmd],
        )
        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})

        # 1. Run with broken Node ABI -> must classify as environment_error and block before Reviewer/Fix/Judge
        res1 = asyncio.run(orch.drive_task(ref))
        self.assertEqual(res1["state"], "blocked", res1)
        st1 = load_state(ref)
        cycle1 = st1["review"]["cycles"][-1]
        self.assertEqual(len(cycle1["checks"]), 1, cycle1["checks"])
        chk = cycle1["checks"][0]
        self.assertEqual(chk["exit_code"], 1)
        self.assertEqual(chk["classification"], "environment_error")
        self.assertIn("NODE_MODULE_VERSION", chk["evidence"]["excerpt"])
        self.assertTrue(chk["evidence"]["log_path"])
        self.assertIsNone(chk["baseline_match"])
        self.assertIsNone(chk["uncertainty"])
        self.assertTrue(chk["next_step"])
        self.assertEqual(cycle1["fixes"], [], "environment_error must not open a Fix")
        self.assertEqual(cycle1["reviews"], [], "environment_error must not invoke Reviewer")
        self.assertEqual(st1["judge"]["verdicts"], [], "environment_error must not consume a Judge round")
        self.assertEqual(st1["rounds"], [])
        self.assertIsNotNone(st1["build_blocker"])
        self.assertEqual(st1["build_blocker"]["reason"], "environment_error")
        self.assertEqual(self._read_codex_calls(tdir), [])

        # Mandatory check remains unsatisfied
        all_chk, _missing, failed_req = checks_satisfied(st1, cycle1, head)
        self.assertTrue(all_chk)
        self.assertIn(cmd, failed_req)

        # Durable notification recorded
        notices = [json.loads(p.read_text()) for p in (tdir / ".run-notifications").glob("*.json")]
        self.assertTrue(any("environment_error" in n["cause"] or "NODE_MODULE_VERSION" in n["cause"] for n in notices), notices)

        # Manual `review fix start` also refuses while blocked by environment_error
        fix_try = run_cli(["review", "fix", "start"], cwd=tree, state_dir=self.state_dir, check=False)
        self.assertNotEqual(fix_try.returncode, 0)

        # Plain re-run without --clear-blocker stays Blocked
        res_plain = asyncio.run(orch.drive_task(ref))
        self.assertEqual(res_plain["state"], "blocked")
        self.assertEqual(len(load_state(ref)["review"]["cycles"][-1]["checks"]), 1)

        # 2. Repair the environment without editing code or moving HEAD, then resume with --clear-blocker
        env_ok.touch()
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=tree), head)
        res2 = asyncio.run(orch.drive_task(ref, clear_blocker=True))
        self.assertEqual(res2["stage"], "human-gate", res2)
        st2 = load_state(ref)
        cycle2 = st2["review"]["cycles"][-1]
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=tree), head)
        self.assertEqual(cycle2["fixes"], [], "recovery must not open any Fix")
        self.assertEqual(st2["rounds"], [], "recovery must not spend any Judge round")
        self.assertEqual(cycle2["checks"][-1]["exit_code"], 0)
        reviewer_calls = [c for c in self._read_codex_calls(tdir) if c["role"] == "reviewer"]
        self.assertEqual(len(reviewer_calls), 1, "Reviewer should run once on base..HEAD after env recovery")
        self.assertNotIn(f"{head}..{head}", reviewer_calls[0]["prompt"])

    def test_recovery_on_already_reviewed_head_and_empty_diff_never_launches_empty_review(self) -> None:
        """build#check-fault-classification"""
        # Case A: Review ALREADY completed on HEAD before check env error + recovery on same HEAD
        env_ok = self.tmp / "already-reviewed-ok"
        check_script = _write_exec(
            self.tmp / "check-already-reviewed.py",
            f'''
import pathlib, sys
if pathlib.Path({str(env_ok)!r}).exists():
    sys.exit(0)
sys.stderr.write("ERR_DLOPEN_FAILED: NODE_MODULE_VERSION 115 != 127\\n")
sys.exit(1)
''',
        )
        cmd = f"python3 {shlex.quote(str(check_script))}"
        ref, tree, tdir, head = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "env-already-rev", full_cmds=[cmd], req_cmds=[cmd],
        )
        base = load_state(ref)["base"]
        with mutate_state(ref) as st:
            st["review"]["cycles"][0]["reviews"] = [{
                "assignment": "cycle-1-initial",
                "range": f"{base}..{head}",
                "head": head,
                "at": "2026-12-23T00:00:00Z",
                "scope": "full",
            }]
        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})
        res1 = asyncio.run(orch.drive_task(ref))
        self.assertEqual(res1["state"], "blocked")
        env_ok.touch()
        res2 = asyncio.run(orch.drive_task(ref, clear_blocker=True))
        self.assertEqual(res2["stage"], "human-gate", res2)
        reviewer_calls = [c for c in self._read_codex_calls(tdir) if c["role"] == "reviewer"]
        self.assertEqual(reviewer_calls, [], "Already-completed review on HEAD must be preserved without re-launching Reviewer")

        # Case B: HEAD == base (empty diff X..X) -> recovery passes check and NEVER launches Reviewer on X..X
        env_ok_b = self.tmp / "empty-diff-ok"
        check_script_b = _write_exec(
            self.tmp / "check-empty-diff.py",
            f'''
import pathlib, sys
if pathlib.Path({str(env_ok_b)!r}).exists():
    sys.exit(0)
sys.stderr.write("ERR_DLOPEN_FAILED: NODE_MODULE_VERSION 115 != 127\\n")
sys.exit(1)
''',
        )
        cmd_b = f"python3 {shlex.quote(str(check_script_b))}"
        ref_b, _tree_b, tdir_b, head_b = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "env-empty-diff",
            full_cmds=[cmd_b], req_cmds=[cmd_b], commit_change=False,
        )
        self.assertEqual(head_b, load_state(ref_b)["base"])
        res_b1 = asyncio.run(orch.drive_task(ref_b))
        self.assertEqual(res_b1["state"], "blocked")
        env_ok_b.touch()
        res_b2 = asyncio.run(orch.drive_task(ref_b, clear_blocker=True))
        self.assertEqual(res_b2["stage"], "human-gate", res_b2)
        reviewer_calls_b = [c for c in self._read_codex_calls(tdir_b) if c["role"] == "reviewer"]
        self.assertEqual(reviewer_calls_b, [], "Reviewer must never be launched on an empty X..X commit range")

    def test_same_exit_code_one_with_code_failure_triggers_fix(self) -> None:
        """build#check-fault-classification"""
        check_script = _write_exec(
            self.tmp / "check-code-fail.py",
            'import sys\nprint("FAILED tests/test_app.py::test_greet - AssertionError: assert 1 == 2")\nsys.exit(1)\n',
        )
        cmd = f"python3 {shlex.quote(str(check_script))}"
        ref, _tree, tdir, _head = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "code-fail", full_cmds=[cmd], req_cmds=[cmd],
        )
        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})
        res = asyncio.run(orch.drive_task(ref))
        # Implementer fix mock blocks on purpose so we can inspect that Fix 1 actually launched!
        st = load_state(ref)
        cycle = st["review"]["cycles"][-1]
        self.assertEqual(cycle["checks"][0]["exit_code"], 1)
        self.assertEqual(cycle["checks"][0]["classification"], "code_failure")
        self.assertEqual(len(cycle["fixes"]), 1, f"code_failure must open Fix 1: {res}")
        self.assertEqual(cycle["fixes"][0]["items"][0]["kind"], "check")
        roles = [c["role"] for c in self._read_codex_calls(tdir)]
        self.assertEqual(roles, ["reviewer", "implementer_fix"])

    def test_transient_error_retries_once_and_blocks_on_double_failure(self) -> None:
        """build#check-fault-classification"""
        # Subtest 1: Transient failure once, then succeeds on bounded retry -> no Fix, no block
        counter_a = self.tmp / "transient-a.count"
        script_a = _write_exec(
            self.tmp / "check-transient-ok.py",
            f'''
import pathlib, sys
p = pathlib.Path({str(counter_a)!r})
n = (int(p.read_text()) if p.exists() else 0) + 1
p.write_text(str(n))
if n == 1:
    sys.stderr.write("HTTP 503 Service Unavailable (ETIMEDOUT)\\n")
    sys.exit(1)
print("ok on retry")
sys.exit(0)
''',
        )
        cmd_a = f"python3 {shlex.quote(str(script_a))}"
        ref_a, _tree_a, _tdir_a, _head_a = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "trans-ok", full_cmds=[cmd_a], req_cmds=[cmd_a],
        )
        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})
        res_a = asyncio.run(orch.drive_task(ref_a))
        self.assertEqual(res_a["stage"], "human-gate", res_a)
        self.assertEqual(int(counter_a.read_text()), 2)
        st_a = load_state(ref_a)
        self.assertEqual(st_a["review"]["cycles"][-1]["fixes"], [])
        self.assertEqual(st_a["review"]["cycles"][-1]["checks"][-1]["exit_code"], 0)

        # Subtest 2: Fails twice with EAI_AGAIN -> stops after 1 retry and blocks cleanly
        counter_b = self.tmp / "transient-b.count"
        script_b = _write_exec(
            self.tmp / "check-transient-fail.py",
            f'''
import pathlib, sys
p = pathlib.Path({str(counter_b)!r})
n = (int(p.read_text()) if p.exists() else 0) + 1
p.write_text(str(n))
sys.stderr.write("getaddrinfo EAI_AGAIN registry.example.test\\n")
sys.exit(1)
''',
        )
        cmd_b = f"python3 {shlex.quote(str(script_b))}"
        ref_b, _tree_b, tdir_b, _head_b = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "trans-fail", full_cmds=[cmd_b], req_cmds=[cmd_b],
        )
        res_b = asyncio.run(orch.drive_task(ref_b))
        self.assertEqual(res_b["state"], "blocked", res_b)
        self.assertEqual(int(counter_b.read_text()), 2, "transient_error must retry exactly once")
        st_b = load_state(ref_b)
        cycle_b = st_b["review"]["cycles"][-1]
        self.assertEqual(cycle_b["checks"][-1]["classification"], "transient_error")
        self.assertEqual(cycle_b["fixes"], [])
        self.assertEqual(self._read_codex_calls(tdir_b), [])
        self.assertEqual(st_b["build_blocker"]["reason"], "transient_error")

    def test_known_accepted_baseline_failure_surfaced_separately_not_routed_to_fix(self) -> None:
        """build#check-fault-classification"""
        mode_file = self.tmp / "baseline-mode"
        mode_file.write_text("known", encoding="utf-8")
        check_script = _write_exec(
            self.tmp / "check-baseline-known.py",
            f'''
import pathlib, sys
mode = pathlib.Path({str(mode_file)!r}).read_text().strip()
if mode == "known":
    print("2026-12-23T12:00:01Z FAILED tests/test_legacy.py::test_known_issue - AssertionError: expected legacy (0.15s)")
else:
    print("FAILED tests/test_feature.py::test_new_bug - AssertionError: new regression")
sys.exit(1)
''',
        )
        cmd = f"python3 {shlex.quote(str(check_script))}"
        ref, tree, tdir, head = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "known-bl", full_cmds=[cmd], req_cmds=[cmd],
        )
        step_id = "check:known-legacy-step"
        with mutate_state(ref) as st:
            base_sha = st["base"]
            st["plan"]["baseline"] = {
                "status": "passed_with_accepted_failures",
                "base_sha": base_sha,
                "steps": {
                    step_id: {
                        "id": step_id,
                        "kind": "check",
                        "label": cmd,
                        "command": cmd,
                        "status": "failed",
                        "fault_category": "base_failure",
                        "exit_code": 1,
                        "detail": "FAILED tests/test_legacy.py::test_known_issue - AssertionError: expected legacy",
                        "error_signature": "failed tests/test_legacy.py::test_known_issue - assertionerror: expected legacy (<dur>)",
                        "log_path": None,
                        "base_sha": base_sha,
                        "scope_fingerprint": "fp-known",
                    }
                },
                "accepted_failures": {
                    step_id: {
                        "step": step_id,
                        "step_status": "failed",
                        "fault_category": "base_failure",
                        "scope_fingerprint": "fp-known",
                        "base_sha": base_sha,
                        "reason": "Legacy test tracked separately",
                        "by": "Owner",
                        "words": "Accepted for this task",
                    }
                },
            }

        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})
        res = asyncio.run(orch.drive_task(ref))
        self.assertEqual(res["stage"], "human-gate", res)
        st = load_state(ref)
        cycle = st["review"]["cycles"][-1]
        chk = cycle["checks"][0]
        self.assertEqual(chk["classification"], "known_baseline_failure")
        self.assertEqual(chk["baseline_match"], step_id)
        self.assertEqual(cycle["fixes"], [], "known_baseline_failure must not route to Fix")
        self.assertEqual(open_defects_and_failures(st, cycle, head), [])

        # Also verify `runweld next --json` surfaces known_baseline_failures separately while in review
        chk_log = tdir / "logs" / "known-bl-check.log"
        chk_log.parent.mkdir(parents=True, exist_ok=True)
        chk_log.write_text(
            "2026-12-23T12:00:01Z FAILED tests/test_legacy.py::test_known_issue - AssertionError: expected legacy (0.15s)\n",
            encoding="utf-8",
        )
        with mutate_state(ref) as st_rev:
            st_rev["stage"] = "review"
            st_rev["review"]["cycles"].append({
                "id": 99, "round": None, "head": head,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            })
        run_cli(
            ["review", "checks", "record", "--cmd", cmd, "--exit", "1", "--head", head, "--log", str(chk_log)],
            cwd=tree,
            state_dir=self.state_dir,
            check=True,
        )
        nxt_known = json.loads(run_cli(["next", "--json"], cwd=tree, state_dir=self.state_dir, check=True).stdout)
        self.assertEqual(len(nxt_known["context"].get("known_baseline_failures") or []), 1, nxt_known["context"])
        self.assertEqual(nxt_known["context"]["known_baseline_failures"][0]["baseline_match"], step_id)

        # Surfaced separately in Reviewer & Judge briefs
        calls = self._read_codex_calls(tdir)
        reviewer_call = next(c for c in calls if c["role"] == "reviewer")
        judge_call = next(c for c in calls if c["role"] == "judge")
        self.assertIn("known_baseline_failure", reviewer_call["prompt"])
        self.assertIn(step_id, reviewer_call["prompt"])
        self.assertIn("known_baseline_failure", judge_call["prompt"])

        # Now prove a NEW different failure on the SAME command IS routed to Fix!
        mode_file.write_text("new", encoding="utf-8")
        (tree / "src" / "app.py").write_text("def greet():\n    return 'regression'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree)
        git_run(["commit", "-m", "feat: new regression"], cwd=tree)
        new_head = git_run(["rev-parse", "HEAD"], cwd=tree)
        with mutate_state(ref) as st:
            st["stage"] = "review"
            st["review"]["cycles"].append({
                "id": 2, "round": None, "head": new_head,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            })
        asyncio.run(orch.drive_task(ref))
        st_new = load_state(ref)
        cycle2 = st_new["review"]["cycles"][-1]
        self.assertEqual(cycle2["checks"][0]["classification"], "code_failure")
        self.assertEqual(len(cycle2["fixes"]), 1, "New regression on same command must route to Fix")

    def test_unknown_ambiguous_failure_blocks_without_baseline_and_routes_with_uncertainty_when_clean(self) -> None:
        """build#check-fault-classification"""
        script = _write_exec(
            self.tmp / "check-ambiguous.py",
            'import sys\nprint("mysterious non-standard failure output")\nsys.exit(1)\n',
        )
        cmd = f"python3 {shlex.quote(str(script))}"

        # Case A: Missing baseline + ambiguous failure -> unknown, blocks with diagnostics (no Fix)
        ref_a, _tree_a, tdir_a, _head_a = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "unk-nobl",
            full_cmds=[cmd], req_cmds=[cmd], with_clean_baseline=False,
        )
        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})
        res_a = asyncio.run(orch.drive_task(ref_a))
        self.assertEqual(res_a["state"], "blocked", res_a)
        st_a = load_state(ref_a)
        chk_a = st_a["review"]["cycles"][-1]["checks"][0]
        self.assertEqual(chk_a["classification"], "unknown")
        self.assertTrue(chk_a["uncertainty"])
        self.assertEqual(st_a["review"]["cycles"][-1]["fixes"], [])
        self.assertEqual(self._read_codex_calls(tdir_a), [])
        self.assertEqual(st_a["build_blocker"]["reason"], "unknown_check_failure")

        # Case B: Clean passing baseline + ambiguous failure -> unknown with uncertainty, routes to Fix
        ref_b, _tree_b, tdir_b, _head_b = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "unk-cleanbl",
            full_cmds=[cmd], req_cmds=[cmd], with_clean_baseline=True,
        )
        asyncio.run(orch.drive_task(ref_b))
        st_b = load_state(ref_b)
        cycle_b = st_b["review"]["cycles"][-1]
        chk_b = cycle_b["checks"][0]
        self.assertEqual(chk_b["classification"], "unknown")
        self.assertTrue(chk_b["uncertainty"])
        self.assertEqual(len(cycle_b["fixes"]), 1, "unknown with clean baseline must route to Fix")
        calls_b = self._read_codex_calls(tdir_b)
        fix_call = next(c for c in calls_b if c["role"] == "implementer_fix")
        rev_call = next(c for c in calls_b if c["role"] == "reviewer")
        self.assertIn("unknown", fix_call["prompt"].lower())
        self.assertIn("ambiguous", fix_call["prompt"].lower())
        self.assertIn("unknown", rev_call["prompt"].lower())

    def test_requirement_unavailability_only_blocks_dependent_done_case(self) -> None:
        """build#check-fault-classification"""
        ref, _tree, tdir, head = _setup_review_task(
            self.tmp,
            self.state_dir,
            self.repo,
            "req-scope",
            full_cmds=["true"],
            req_cmds=["true"],
            done_line="1. Simulator flow works\n2. CLI output works",
            requirements={"simulator": "Boot the iOS simulator"},
            verification={
                1: {
                    "setup": "Prepare simulator state",
                    "action": "Launch simulator screen",
                    "interactions": ["Tap button"],
                    "expected": "Screen updates",
                    "cleanup": "Close simulator screen",
                    "needs": ["simulator"],
                    "mocks": [],
                },
                2: {
                    "setup": "Prepare CLI fixture",
                    "action": "Run CLI command",
                    "interactions": ["Inspect stdout"],
                    "expected": "CLI prints greeting",
                    "cleanup": "Clean temp files",
                    "needs": [],
                    "mocks": [],
                },
            },
        )
        orch = TaskOrchestrator(binary_overrides={"codex": str(self.fake_codex)})
        res1 = asyncio.run(orch.drive_task(ref))
        self.assertEqual(res1["state"], "blocked", res1)
        st1 = load_state(ref)
        cycle1 = st1["review"]["cycles"][-1]
        self.assertEqual(st1["build_blocker"]["reason"], "requirement_unavailable")
        self.assertEqual(st1["build_blocker"]["cases"], [1])
        self.assertEqual(cycle1["fixes"], [])
        self.assertEqual(st1["judge"]["verdicts"], [])
        outcomes = {r["case"]: r["outcome"] for r in cycle1["results"]}
        self.assertEqual(outcomes, {1: "not-reached", 2: "passed"})
        self.assertEqual(cycle1["checks"][0]["exit_code"], 0)

        # Make simulator available and clear blocker -> ONLY Done #1 re-runs; Done #2, Reviewer, and checks are NOT re-run!
        (tdir / ".sim-ready").touch()
        res2 = asyncio.run(orch.drive_task(ref, clear_blocker=True))
        self.assertEqual(res2["stage"], "human-gate", res2)
        calls = self._read_codex_calls(tdir)
        verifier_calls = [c for c in calls if c["role"] == "verifier"]
        reviewer_calls = [c for c in calls if c["role"] == "reviewer"]
        self.assertEqual(len(verifier_calls), 2)
        self.assertIn("### Done #1", verifier_calls[1]["prompt"])
        self.assertNotIn("### Done #2", verifier_calls[1]["prompt"])
        self.assertEqual(len(reviewer_calls), 1, "Reviewer must not re-run after requirement recovery on same HEAD")
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=Path(st1["worktree"])), head)

    def test_cli_review_checks_record_persists_classification_and_redacts_secrets(self) -> None:
        """build#check-fault-classification"""
        ref, tree, tdir, _head = _setup_review_task(
            self.tmp, self.state_dir, self.repo, "cli-chk", full_cmds=["npm test"], req_cmds=["npm test"],
        )
        write_local_secrets(ref.project, env={"API_TOKEN": "super-secret-token-999"})
        log_file = tdir / "logs" / "manual-check.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            "Using token super-secret-token-999\n"
            "Error: connect ECONNREFUSED 127.0.0.1:5432\n",
            encoding="utf-8",
        )
        rec = json.loads(
            run_cli(
                ["review", "checks", "record", "--cmd", "npm test", "--exit", "1", "--log", str(log_file), "--json"],
                cwd=tree,
                state_dir=self.state_dir,
                check=True,
            ).stdout
        )
        self.assertEqual(rec["classification"], "environment_error")
        self.assertNotIn("super-secret-token-999", rec["evidence"]["excerpt"])
        self.assertIn("ECONNREFUSED", rec["evidence"]["excerpt"])
        self.assertEqual(rec["evidence"]["log_path"], str(log_file))

        # Passing exit=0 with --classification is rejected
        bad = run_cli(
            ["review", "checks", "record", "--cmd", "npm test", "--exit", "0", "--classification", "code_failure"],
            cwd=tree,
            state_dir=self.state_dir,
            check=False,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("bad-check-classification", bad.stderr)


if __name__ == "__main__":
    unittest.main()
