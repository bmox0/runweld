"""Tests for full engine lifecycle, daemon recovery, PID-reuse safety, decision validation, and cycle-2 incremental review."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from runweld.cli.commands.build_review import open_defects_and_failures
from runweld.engine.herdr import herdr_terminal_name
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.supervisor import launch_detached_run
from runweld.factory.config import write_local_secrets
from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref
from runweld.ui.evidence import read_commit_patch
from runweld.ui.snapshot import build_global_snapshot
from runweld.workflow.workspace import run_task_setup
from cli_helpers import (
    HELPERS_DIR,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


def write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestRunweldEngineLifecycle(unittest.TestCase):
    def test_engine_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td, ExitStack() as cleanup:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            fdir = (tmp / "factory").resolve()
            repo = make_repo(tmp, "app")
            daemon_status = run_cli(["daemon", "status", "--json"], cwd=repo, state_dir=sdir)
            assert daemon_status.returncode == 0, f"daemon status must be available: {daemon_status.stderr}"
            assert json.loads(daemon_status.stdout)["running"] is False
            cleanup.callback(run_cli, ["daemon", "stop"], cwd=repo, state_dir=sdir)
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=repo)
            git_run(["commit", "-m", "feat: seed app"], cwd=repo)

            # Fake Codex CLI driving the ENTIRE lifecycle (clarify -> spec -> plan -> build -> review(defect) -> fix -> judge(question -> pass) -> land)
            fake_codex = write_exec(
                tmp / "fake-codex",
                "#!/usr/bin/env python3\n"
                f"import sys\nsys.path.insert(0, {str(HELPERS_DIR)!r})\n" + """
from cli_helpers import verification_steps, write_run_contract
import json, os, pathlib, re, subprocess, sys, time, tomllib

args = sys.argv[1:]
out_file = None
for i, a in enumerate(args):
    if a in ("-o", "--output-last-message") and i + 1 < len(args):
        out_file = pathlib.Path(args[i + 1])

prompt = sys.stdin.read()
cwd = pathlib.Path.cwd()

def emit(obj):
    text = "```json\\n" + json.dumps(obj) + "\\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": "codex-life-1"}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)

def git_run(*gargs):
    return subprocess.run(["git", *gargs], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()

tdir_env = os.environ.get("RUNWELD_TASK_PATH")
tdir = pathlib.Path(tdir_env) if tdir_env else None

# Optional slow mode for detach + stop tests
slow_marker = os.environ.get("FAKE_SLOW_SECONDS")
if slow_marker and "# Implementer Brief" in prompt:
    flag = cwd / ".slow-done"
    if not flag.exists():
        time.sleep(float(slow_marker))

if "# Handoff Synthesis" in prompt or "**Current stage:** `clarify`" in prompt or "**Current stage:** `prototype`" in prompt:
    raise RuntimeError(f"Removed/non-LLM prompt must not be invoked: {prompt[:200]}")
elif "**Current stage:** `plan`" in prompt and tdir is not None:
    assert "Use Hello <name>" in prompt and "Return empty string" in prompt, f"missing clarify Q&A in plan prompt: {prompt[:400]}"
    (tdir / "spec.md").write_text("# Add greet helper\\n\\n## Why\\nGreet users.\\n\\n## Spec\\nnone\\n", encoding="utf-8")
    (tdir / "plan.md").write_text(
        "# Add greet helper\\n\\n## Phases\\n\\n"
        "### Phase 1: Greet helper\\nTerritory: src/greet.py\\nWaits: none\\n\\n"
        "## Done\\n\\n1. greet works — you check\\n",
        encoding="utf-8",
    )
    write_run_contract(tdir, phase_checks={1: ["test -f src/greet.py"]})
    (tdir / "summary.md").write_text("One phase adding src/greet.py.\\n", encoding="utf-8")
    emit({"reply": "Plan compiled: 1 phase.", "stage_action": "ready", "questions": []})
elif "# Implementer Brief" in prompt:
    if "feat-cycle2" in prompt:
        (cwd / "src" / "feature.py").write_text("def feature():\\n    return 42\\n", encoding="utf-8")
        git_run("add", "src/feature.py")
        git_run("commit", "-m", "feat: add cycle2 feature")
        sha = git_run("rev-parse", "HEAD")
        emit({"status": "done", "became": "Added feature helper", "commits": [sha], "checks": {"test -f src/feature.py": "passed"}})
    elif "- **Territory:** src/greet.py" in prompt and "src/helper.py" not in prompt:
        emit({
            "status": "blocked",
            "reason": "needs_grant",
            "question": "Need shared helper src/helper.py outside src/greet.py territory",
            "paths": ["src/helper.py"],
        })
    else:
        if "src/helper.py" in prompt:
            (cwd / "src" / "helper.py").write_text("def fmt_greeting(name):\\n    return f'Hello {name}'\\n", encoding="utf-8")
            git_run("add", "src/helper.py")
        (cwd / "src" / "greet.py").write_text("def greet(name):\\n    return f'Hello {name}'\\n", encoding="utf-8")
        git_run("add", "src/greet.py")
        git_run("commit", "-m", "feat: add greet helper")
        sha = git_run("rev-parse", "HEAD")
        emit({"status": "done", "became": "Added greet helper", "commits": [sha], "checks": {
            "test -f src/greet.py": "passed"
        }})
elif prompt.startswith("# Round ") and "Brief (" in prompt:
    (cwd / "tests").mkdir(exist_ok=True)
    (cwd / "tests" / "test_feature.py").write_text("def test_feature():\\n    assert 42 == 42\\n", encoding="utf-8")
    git_run("add", "tests/test_feature.py")
    git_run("commit", "-m", "test: add unit test for feature")
    sha = git_run("rev-parse", "HEAD")
    emit({"status": "done", "became": "Added test-only unit test", "commits": [sha], "note_sources": {"1": "P1"}})
elif "# Fix Brief" in prompt:
    assert "Handle empty name" in prompt, f"missing defect in fix brief: {prompt[:400]}"
    assert "Public helper must have docstring" in prompt, f"missing convention finding in fix brief: {prompt[:400]}"
    (cwd / "src" / "greet.py").write_text(
        "def greet(name):\\n    \\\"\\\"\\\"Greet user.\\\"\\\"\\\"\\n    return '' if not name.strip() else f'Hello {name}'\\n",
        encoding="utf-8",
    )
    git_run("add", "src/greet.py")
    git_run("commit", "-m", "fix: handle blank name and add docstring in greet")
    sha = git_run("rev-parse", "HEAD")
    emit({"status": "done", "became": "Handled blank name and satisfied docstring convention", "commits": [sha]})
elif "# Reviewer Brief" in prompt:
    import re as _re
    cov = [{"req": r, "status": "verified", "evidence": "Checked in fixture"} for r in _re.findall(r"^- `((?:done|spec):[^`]+)`", prompt, _re.M)]
    if "feat-cycle2" in prompt:
        emit({"summary": "Clean cycle review", "findings": [], "coverage": cov})
    else:
        content = (cwd / "src" / "greet.py").read_text(encoding="utf-8")
        if "not name.strip()" not in content or "Greet user." not in content:
            emit({
                "summary": "Missing blank-name check and AGENTS.md docstring convention",
                "findings": [
                    {"kind": "defect", "text": "Handle empty name", "where": "src/greet.py:1"},
                    {"kind": "convention", "text": "Public helper must have docstring per AGENTS.md", "where": "src/greet.py:1", "source": "AGENTS.md"},
                ],
                "coverage": cov,
            })
        else:
            emit({"summary": "Clean review", "findings": [], "coverage": cov})
elif "# Verify Brief" in prompt and tdir is not None:
    vlog = pathlib.Path(__file__).with_name("verifier-runs.log")
    with vlog.open("a", encoding="utf-8") as fh:
        fh.write("verify\\n")
    art = tdir / "artifacts"
    art.mkdir(parents=True, exist_ok=True)
    head = git_run("rev-parse", "--short", "HEAD")
    capture = art / f"case-1-{head}.png"
    capture.write_bytes(b"\\x89PNG\\r\\n\\x1a\\n")
    subprocess.run([sys.executable, "-B", "-c", "from src.feature import feature; assert feature() == 42"], check=True)
    run = tomllib.loads((tdir / "run.toml").read_text())
    steps = verification_steps(tdir, 1, run=run, capture=capture, detail="feature() returned 42")
    emit({"summary": "Verified Done case 1", "results": [{"case": 1, "outcome": "passed", "steps": steps}]})
elif "# Judge Brief" in prompt:
    if "feat-cycle2" in prompt:
        emit({
            "verdict": "pass",
            "report": "Cycle 2 incremental verification passed.",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [{"behavior": "Updated greet helper per feedback round", "plan_ref": "Phase 1"}],
            "notes": [],
        })
    elif "Return empty string for blank name" not in prompt:
        emit({
            "verdict": "question",
            "report": "Need confirmation on blank name behavior.",
            "predicted": "pass",
            "decisions": [],
            "notes": [],
            "question": "Should greet('') return empty string?",
        })
    else:
        emit({
            "verdict": "pass",
            "report": "Confirmed and verified.",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [{"behavior": "Implemented greet helper per plan", "plan_ref": "Phase 1"}],
            "notes": [],
        })
elif "# Land Brief" in prompt:
    if "feat-auto" in prompt:
        bm = re.search(r"base `([0-9a-f]+)`", prompt)
        if bm:
            git_run("reset", "--soft", bm.group(1))
            git_run("commit", "-m", "feat: add greet helper\\n\\nSquashed landed commit body for finish inspection.")
    emit({"guide": "## Review Guide\\n\\nCheck [Plan](plan.md) and `src/greet.py`.\\n", "merge_message": "Add greet helper",
          "history_note": "Retain separate commits for the feature and its feedback tests."})
else:
    raise RuntimeError(f"Unhandled prompt: {prompt[:200]}")
""",
            )

            run_cli(["factory", "init", "personal", str(fdir)], cwd=tmp, state_dir=sdir, check=True)
            run_cli(
                ["profile", "add", "fixture", "--factory", "personal",
                 "--primary", "gpt-5", "--primary-provider", "codex",
                 "--secondary", "gpt-5-mini", "--secondary-provider", "codex"],
                cwd=tmp, state_dir=sdir, check=True,
            )
            run_cli(
                [
                    "project",
                    "onboard",
                    "--factory",
                    "personal",
                    "--profile",
                    "fixture",
                    "--finish-how",
                    "ff-only",
                    "--finish-target",
                    "main",
                    "--phase-check",
                    "true",
                    "--full-check",
                    "true",
                    "--required-check",
                    "true",
                ],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            rbins = ["--runner-bin", f"codex={fake_codex}"]

            # ------------------------------------------------------------------
            # 1. Pure Human-Decisions-Only Full Lifecycle (Native-Agent Clarify + Autonomous Engine)
            # ------------------------------------------------------------------
            # Start task cleanly (NO nested LLM on clarify!)
            started = json.loads(
                run_cli(["task", "start", "feat-auto", "--goal", "Add greet helper", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            tree = Path(started["worktree"])
            tdir = Path(started["task_dir"])
            assert started["stage"] == "clarify", started

            # Engine `drive_task` on clarify MUST NOT spawn a nested LLM — returns waiting_human immediately
            run_clarify = json.loads(
                run_cli(["run", "feat-auto", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert run_clarify["ok"] and run_clarify["outcome"] == "waiting_human" and run_clarify["stage"] == "clarify", run_clarify
            assert run_clarify.get("state") and run_clarify.get("reason") and isinstance(run_clarify.get("actions"), list), run_clarify
            tref_auto = resolve_task_ref(task_id="feat-auto", cwd=tree)
            assert db.list_attempts(tref_auto.pk) == [], "clarify must NOT spawn a nested LLM"

            # Simulate native-agent Clarify using durable CLI
            nxt_pending = json.loads(run_cli(["next", "feat-auto", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert nxt_pending["stage"] == "clarify" and nxt_pending["goal"] == "Add greet helper", nxt_pending
            assert nxt_pending["context"]["discovery"]["clarify"]["status"] == "pending", nxt_pending["context"]
            assert any("runweld clarify start" in (a.get("command") or "") for a in nxt_pending["actions"]), nxt_pending["actions"]

            run_cli(["clarify", "start", "feat-auto", "--json"], cwd=tree, state_dir=sdir, check=True)
            run_cli(["clarify", "save", "feat-auto", "--question", "Confirm greeting format?", "--json"], cwd=tree, state_dir=sdir, check=True)

            # Verify canonical status consistency across `task list`, `next`, and `snapshot`
            tlist = json.loads(run_cli(["task", "list", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            nxt = json.loads(run_cli(["next", "feat-auto", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            snap, _ = build_global_snapshot()
            t_snap = next(t for p in snap["projects"] for t in p["tasks"] if t["id"] == "feat-auto")
            assert tlist[0]["state"] == nxt["state"] == t_snap["state"] == "waiting", (tlist[0], nxt["state"], t_snap["state"])

            # Session-Switch Resilience: fresh `runweld next --details --json` restores goal + open clarify question
            nxt_resume = json.loads(run_cli(["next", "feat-auto", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert nxt_resume["goal"] == "Add greet helper", nxt_resume
            assert "Confirm greeting format?" in nxt_resume["context"]["discovery"]["clarify"]["questions"], nxt_resume["context"]
            for key in ("discovery", "decisions", "notes", "handoff_path", "handoff_summary", "herdr_terminal", "dashboard_url"):
                assert key in nxt_resume["context"], (key, nxt_resume["context"])

            # Save human answer & decision, plus one-shot Q&A recording (without leaving open questions)
            saved_clear = json.loads(
                run_cli(
                    [
                        "clarify", "save", "feat-auto",
                        "--clear-questions",
                        "--answer", "Use Hello <name>",
                        "--result", "greet(name) returns Hello <name>",
                        "--json",
                    ],
                    cwd=tree, state_dir=sdir, check=True,
                ).stdout
            )
            assert saved_clear["questions"] == [] and len(saved_clear["qa"]) == 1, saved_clear

            saved_oneshot = json.loads(
                run_cli(
                    [
                        "clarify", "save", "feat-auto",
                        "--question", "Support empty name?",
                        "--answer", "Return empty string",
                        "--json",
                    ],
                    cwd=tree, state_dir=sdir, check=True,
                ).stdout
            )
            assert saved_oneshot["questions"] == [], saved_oneshot
            assert saved_oneshot["qa"] == [
                {"question": "Confirm greeting format?", "answer": "Use Hello <name>"},
                {"question": "Support empty name?", "answer": "Return empty string"},
            ], saved_oneshot

            # Item #6: structured clarify save (--context + --option) -> next --details --json -> --clear-questions preserves context/options in qa & handoff.md
            saved_struct = json.loads(
                run_cli(
                    [
                        "clarify", "save", "feat-auto",
                        "--context", "Structured proposal",
                        "--option", "Option A",
                        "--option", "Option B",
                        "--question", "Pick one?",
                        "--json",
                    ],
                    cwd=tree, state_dir=sdir, check=True,
                ).stdout
            )
            assert len(saved_struct["questions"]) == 1 and isinstance(saved_struct["questions"][0], dict), saved_struct
            assert saved_struct["questions"][0]["question"] == "Pick one?", saved_struct["questions"][0]
            assert saved_struct["questions"][0]["context"] == "Structured proposal", saved_struct["questions"][0]
            assert saved_struct["questions"][0]["options"] == ["Option A", "Option B"], saved_struct["questions"][0]

            nxt_struct = json.loads(run_cli(["next", "feat-auto", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert nxt_struct["stage"] == "clarify" and nxt_struct["state"] == "waiting", nxt_struct

            saved_clear_struct = json.loads(
                run_cli(
                    [
                        "clarify", "save", "feat-auto",
                        "--clear-questions",
                        "--answer", "Option A",
                        "--json",
                    ],
                    cwd=tree, state_dir=sdir, check=True,
                ).stdout
            )
            assert saved_clear_struct["questions"] == [], saved_clear_struct
            pick_qa = next((item for item in saved_clear_struct["qa"] if item.get("question") == "Pick one?"), None)
            assert pick_qa == {
                "question": "Pick one?",
                "answer": "Option A",
                "context": "Structured proposal",
                "options": ["Option A", "Option B"],
            }, saved_clear_struct["qa"]

            # Deterministic handoff (ZERO nested LLM call!) and durable resume verification
            ho = json.loads(
                run_cli(["handoff", "feat-auto", "--summary", "Clarify settled", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert ho["ok"] and (tdir / "handoff.md").is_file(), ho
            assert db.list_attempts(tref_auto.pk) == [], "deterministic handoff must NOT spawn an LLM"

            nxt_ho = json.loads(run_cli(["next", "feat-auto", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            handoff_md = nxt_ho["context"].get("handoff_md") or ""
            assert "Confirm greeting format?" in handoff_md and "Use Hello <name>" in handoff_md, handoff_md
            assert "Support empty name?" in handoff_md and "Return empty string" in handoff_md, handoff_md
            assert "Structured proposal" in handoff_md and "Option A" in handoff_md and "Option B" in handoff_md, handoff_md
            assert "Clarify settled" in (nxt_ho["context"].get("handoff_summary") or ""), nxt_ho["context"]
            nxt_brief = json.loads(run_cli(["next", "feat-auto", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert "handoff_md" not in (nxt_brief.get("context") or {}), nxt_brief.get("context")
            assert (nxt_brief.get("context") or {}).get("handoff_path"), nxt_brief.get("context")

            # Human confirms discovery -> pauses at prototype choice (deterministic handoff, zero LLM calls)
            ap_clarify = json.loads(
                run_cli(["approve", "feat-auto", "--by", "Oleg", "--words", "confirmed", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert ap_clarify["ok"] and ap_clarify["stage"] == "prototype", ap_clarify
            assert db.list_attempts(tref_auto.pk) == [], "clarify approval must remain deterministic (zero LLM calls)"

            # Engine `drive_task` on prototype MUST NOT spawn a nested LLM either
            run_proto = json.loads(
                run_cli(["run", "feat-auto", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert run_proto["ok"] and run_proto["outcome"] == "waiting_human" and run_proto["stage"] == "prototype", run_proto
            assert db.list_attempts(tref_auto.pk) == [], "prototype must NOT spawn a nested LLM"

            # Human skips prototype -> Engine AUTOMATICALLY drafts optional spec + compiles plan and pauses at plan-approval (Iron Gate #1) with revision!
            sk_proto = json.loads(
                run_cli(["skip", "feat-auto", "--by", "Oleg", "--words", "no prototype", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert sk_proto["ok"] and sk_proto["stage"] == "plan", sk_proto
            assert sk_proto["run"] and sk_proto["run"]["state"] == "waiting" and sk_proto["run"]["checkpoint"] == "plan-approval", sk_proto
            plan_rev = sk_proto["run"]["revision"]
            assert plan_rev, sk_proto
            nxt_plan = json.loads(run_cli(["next", "feat-auto", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert nxt_plan["context"]["plan_revision"] == plan_rev, nxt_plan["context"]

            # Human approves plan (revision-bound!) -> Engine AUTOMATICALLY auto-grants needs_grant -> drives build -> review(defect+convention) -> fix -> re-review -> judge(question)!
            ap_plan = json.loads(
                run_cli(["approve", "feat-auto", "--revision", plan_rev, "--by", "Oleg", "--words", "build it", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert ap_plan["ok"] and ap_plan["stage"] == "judge", ap_plan
            assert ap_plan["run"]["checkpoint"] == "judge-question", ap_plan

            # Item #4: verify Engine auto-granted src/helper.py without stopping for human and recorded grant + decision
            st_after_build = load_state(tref_auto)
            phase1 = st_after_build["plan"]["phases"][0]
            assert "src/helper.py" in (phase1.get("grants") or []), phase1
            assert any(h.get("action") == "build.grant" and "src/helper.py" in (h.get("detail") or "") for h in st_after_build.get("history") or []), st_after_build["history"]
            assert any("src/helper.py" in (d.get("answer") or "") or "src/helper.py" in (d.get("question") or "") for d in st_after_build.get("decisions") or []), st_after_build["decisions"]
            # Item #8: verify Reviewer's convention finding was recorded and fixed alongside defect before Judge ran
            c1_findings = st_after_build["review"]["cycles"][0]["findings"]
            assert any(f.get("kind") == "convention" for f in c1_findings), c1_findings
            assert len(st_after_build["review"]["cycles"][0]["fixes"]) >= 1, st_after_build["review"]["cycles"][0]

            # Human answers judge question with --run -> Engine AUTOMATICALLY resumes judge(pass) -> land (squashes commits!) -> human-gate!
            ans_judge = json.loads(
                run_cli(["judge", "answer", "feat-auto", "--text", "Return empty string for blank name", "--run", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert ans_judge["run"] and ans_judge["run"]["ok"] and ans_judge["run"]["stage"] == "human-gate", ans_judge
            hg_rev = ans_judge["run"]["revision"]
            assert hg_rev, ans_judge
            nxt_hg = json.loads(run_cli(["next", "feat-auto", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert nxt_hg["context"]["human_gate_revision"] == hg_rev, nxt_hg["context"]

            # Human accepts at human-gate (page-revision-bound!) -> finish -> finish apply -> completed!
            ap_hg = json.loads(
                run_cli(["approve", "feat-auto", "--revision", hg_rev, "--by", "Oleg", "--words", "ship it", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
            )
            assert ap_hg["ok"] and ap_hg["stage"] == "finish", ap_hg
            fin = json.loads(run_cli(["finish", "apply", "feat-auto", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert fin["status"] == "merged", fin
            st_fin = json.loads(run_cli(["task", "status", "feat-auto", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert st_fin["state"] == "completed", st_fin

            # Item #12: verify finish.merged_commit, snapshot finish.landed_commit + commit_stats, and read_commit_patch on squashed commit
            st_fin_raw = load_state(tref_auto)
            landed_head = (st_fin_raw["judge"]["land"].get("verified") or {}).get("head")
            merged_commit = st_fin_raw["finish"].get("merged_commit")
            phase1_commits = (st_fin_raw["plan"]["phases"][0].get("report") or {}).get("commits") or []
            assert landed_head and merged_commit == landed_head, (landed_head, merged_commit)
            assert merged_commit not in phase1_commits, f"expected squashed landed commit distinct from phase commits: {merged_commit} vs {phase1_commits}"
            landed_patch = read_commit_patch(repo, st_fin_raw, merged_commit).decode("utf-8")
            assert "feat: add greet helper" in landed_patch and "Squashed landed commit body" in landed_patch, landed_patch[:400]
            snap_fin, _ = build_global_snapshot()
            t_fin = next(t for p in snap_fin["projects"] for t in p["tasks"] if t["id"] == "feat-auto")
            lc = (t_fin.get("finish") or {}).get("landed_commit")
            assert isinstance(lc, dict) and lc.get("sha") == merged_commit, lc
            assert lc.get("subject") == "feat: add greet helper", lc
            assert "Squashed landed commit body" in (lc.get("body") or ""), lc
            assert int(lc.get("files") or 0) >= 1 and int(lc.get("added") or 0) >= 1 and isinstance(lc.get("removed"), int), lc
            assert merged_commit in (t_fin.get("commit_stats") or {}), t_fin.get("commit_stats")

            # ------------------------------------------------------------------
            # 2. Empty local_env values MUST NOT clobber os.environ
            # ------------------------------------------------------------------
            pref = db.get_project_by_key("personal", "app")
            write_local_secrets(pref, env={"NODE_ENV": "", "CUSTOM_SECRET": "ok123"}, accounts={}, notes={})
            os.environ["NODE_ENV"] = "production"
            try:
                t_env = json.loads(run_cli(["task", "start", "env-test", "--goal", "Check env", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                tref_env = resolve_task_ref(task_id="env-test", cwd=Path(t_env["worktree"]))
                orch_env = TaskOrchestrator()
                r_env = orch_env._runner_env(tref_env, load_state(tref_env))
                assert "NODE_ENV" not in r_env and r_env.get("CUSTOM_SECRET") == "ok123", r_env
                # Verify setup command sees outer NODE_ENV="production", NOT ""!
                st_env = load_state(tref_env)
                st_env["run"]["runtime"]["setup"] = 'test "$NODE_ENV" = "production" && test "$CUSTOM_SECRET" = "ok123"'
                setup_info = run_task_setup(tref_env, st_env, preview=False)
                assert setup_info["already_done"] is True
            finally:
                os.environ.pop("NODE_ENV", None)
            run_cli(["task", "cancel", "env-test", "--by", "Oleg", "--reason", "cleanup"], cwd=repo, state_dir=sdir, check=True)
            st_canc = json.loads(run_cli(["task", "status", "env-test", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert st_canc["state"] == "cancelled", st_canc

            # ------------------------------------------------------------------
            # 3. Daemon restart recovers two independent tasks [build#live-process-recovery].
            # ------------------------------------------------------------------
            def _prep_build_task(tid: str):
                created = json.loads(run_cli(["task", "start", tid, "--goal", f"Goal {tid}", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                tw = Path(created["worktree"])
                td_path = Path(created["task_dir"])
                complete_clarify(result="Add a source module in the task worktree.", cwd=tw, state_dir=sdir)
                run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tw, state_dir=sdir, check=True)
                run_cli(["plan", "start"], cwd=tw, state_dir=sdir, check=True)
                (td_path / "plan.md").write_text(
                    f"# {tid}\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/\nWaits: none\n\n## Done\n\n1. ok — you check\n",
                    encoding="utf-8",
                )
                (td_path / "summary.md").write_text("One phase.\n", encoding="utf-8")
                write_run_contract(td_path, phase_checks={1: ["test -f src/conv.py" if tid == "feat-conv" else "test -f src/greet.py"]})
                run_cli(["plan", "compile"], cwd=tw, state_dir=sdir, check=True)
                satisfy_baseline(cwd=tw, state_dir=sdir)
                rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tw, state_dir=sdir, check=True).stdout)["revision"]
                run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tw, state_dir=sdir, check=True)
                return resolve_task_ref(task_id=tid, cwd=tw), tw

            tref_a, tree_a = _prep_build_task("task-a")
            tref_b, tree_b = _prep_build_task("task-b")

            # Autonomous runs require a running local host [distribution#execution-host].
            for detach in ([], ["--detach"]):
                missing_hc = run_cli(
                    ["run", "task-a", *detach, *rbins, "--json"], cwd=tree_a, state_dir=sdir,
                    env={"RUNWELD_HC_BIN": str(tmp / "missing-hc")},
                )
                assert missing_hc.returncode != 0 and "hc" in missing_hc.stderr, missing_hc
                assert not db.list_attempts(tref_a.pk), "missing host must leave the task undispatched"

            cleanup.callback(run_cli, ["stop", "task-a"], cwd=tree_a, state_dir=sdir)
            cleanup.callback(run_cli, ["stop", "task-b"], cwd=tree_b, state_dir=sdir)
            old_slow = os.environ.get("FAKE_SLOW_SECONDS")
            os.environ["FAKE_SLOW_SECONDS"] = "40"
            try:
                det_a = json.loads(
                    run_cli(["run", "task-a", "--detach", *rbins, "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout
                )
                assert det_a["ok"] and det_a["detached"] and det_a["backend"] == "hc", det_a
                os.environ["RUNWELD_TEST_HC_DROP_ACK"] = "1"
                try:
                    unconfirmed = launch_detached_run(
                        tref_b, wait_seconds=0.01, runner_bins={"codex": str(fake_codex)},
                    )
                finally:
                    os.environ.pop("RUNWELD_TEST_HC_DROP_ACK", None)
                assert not unconfirmed["ok"] and unconfirmed["outcome"] == "start_unconfirmed", unconfirmed
                dup_b = run_cli(["run", "task-b", "--detach", *rbins, "--json"], cwd=tree_b, state_dir=sdir)
                assert dup_b.returncode != 0 and json.loads(dup_b.stdout)["outcome"] == "already_running"

                def wait_for(ready, timeout=12):
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        if value := ready():
                            return value
                        time.sleep(0.075)
                    raise AssertionError("daemon did not reconcile the task before the deadline")

                def worker(tref):
                    atts = db.list_attempts(tref.pk)
                    return atts[-1] if atts and atts[-1]["worker_pid"] else None

                worker_a = wait_for(lambda: worker(tref_a))
                worker_b = wait_for(lambda: worker(tref_b))
                daemon = json.loads(run_cli(["daemon", "status", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                same_daemon = json.loads(run_cli(["daemon", "start", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
                assert daemon["running"] and same_daemon["pid"] == daemon["pid"]
                paused_daemon = json.loads(run_cli(["daemon", "stop", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                assert not paused_daemon["running"]
                assert all(db.pid_matches(w["worker_pid"], w["worker_start_token"]) for w in (worker_a, worker_b))
                daemon = json.loads(run_cli(["daemon", "start", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                assert daemon["running"] and daemon["pid"] != same_daemon["pid"]

                meta = json.loads((sdir / "run-daemon.json").read_bytes())
                for malformed in (b"[]\n", b"null\n", b'{"token":[]}\n'):
                    with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3) as client:
                        client.sendall(malformed)
                assert db.pid_matches(daemon["pid"], meta["token"])

                os.kill(daemon["pid"], signal.SIGKILL)
                wait_for(lambda: not db.pid_matches(daemon["pid"], meta["token"]))
                os.kill(det_a["pid"], signal.SIGKILL)
                lost = wait_for(lambda: (
                    result if (result := json.loads(run_cli(
                        ["task", "status", "task-a", "--json"], cwd=tree_a, state_dir=sdir, check=True,
                    ).stdout))["state"] == "blocked" else None
                ))
                assert "Supervisor exited" in lost["display_status"]["reason"], lost
                assert db.pid_matches(worker_a["worker_pid"], worker_a["worker_start_token"]), worker_a
                restarted = json.loads(run_cli(["daemon", "start", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                assert restarted["pid"] != daemon["pid"]
                wait_for(lambda: (
                    lease if (lease := db.get_task_lease(tref_a.pk)) and lease["owner_pid"] != det_a["pid"] else None
                ))
                for tref, before in ((tref_a, worker_a), (tref_b, worker_b)):
                    atts = db.list_attempts(tref.pk)
                    assert len(atts) == 1 and atts[0]["id"] == before["id"], atts
                    assert db.pid_matches(before["worker_pid"], before["worker_start_token"]), before
                terminals = [json.loads(p.read_text()) for p in (sdir / "fake-hc").glob("t*.json")]
                for tref in (tref_a, tref_b):
                    assert sum(t["labels"].get("herdr.tab") == f"tab-{herdr_terminal_name(tref)}" for t in terminals) == 1

                # Both tasks report canonical state == "running" across task list, next, and snapshot!
                snap_run, _ = build_global_snapshot()
                by_id = {t["id"]: t for p in snap_run["projects"] for t in p["tasks"]}
                assert by_id["task-a"]["state"] == "running" and by_id["task-b"]["state"] == "running", by_id

                # Stop ONLY task-a -> task-a becomes idle (NOT cancelled), sibling task-b stays running!
                stop_a = json.loads(run_cli(["stop", "task-a", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
                assert stop_a["ok"] and stop_a["stopped"] is True and stop_a["status"] == "active" and stop_a["state"] == "idle", stop_a
                st_b_now = json.loads(run_cli(["task", "status", "task-b", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout)
                assert st_b_now["state"] == "running", f"sibling task-b must remain running after stopping task-a: {st_b_now}"

                # Clean up task-b as well
                stop_b = json.loads(run_cli(["stop", "task-b", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout)
                assert stop_b["ok"] and stop_b["stopped"] is True and stop_b["state"] == "idle", stop_b
                run_cli(["daemon", "stop", "--json"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["daemon", "start", "--json"], cwd=repo, state_dir=sdir, check=True)
                assert db.has_live_task_process(tref_a.pk) is None
                assert db.has_live_task_process(tref_b.pk) is None
            finally:
                if old_slow is None:
                    os.environ.pop("FAKE_SLOW_SECONDS", None)
                else:
                    os.environ["FAKE_SLOW_SECONDS"] = old_slow

            # Resume task-a only after an explicit request.
            res_resume = json.loads(run_cli(
                ["run", "task-a", *rbins, "--json"], cwd=tree_a, state_dir=sdir, check=True,
                env={"RUNWELD_TEST_HC_EXIT_DELAY": "8"},
            ).stdout)
            assert res_resume["ok"] and res_resume["stage"] == "judge", res_resume
            # Retry removal after committed application and after hc publishes the successful exit.
            applied_workers = [a for a in db.list_attempts(tref_a.pk) if a.get("applied_at") and a["provider"] != "shell"]
            assert applied_workers
            wait_for(lambda: all(
                (tref_a.task_dir / "logs" / f"attempt-{a['id']}.worker" / "cleaned").is_file()
                for a in applied_workers
            ), timeout=25)

            # ------------------------------------------------------------------
            # 4. PID-reuse safety: mismatched start_token MUST NEVER signal an unrelated process!
            # ------------------------------------------------------------------
            bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
            try:
                db.acquire_task_lease(
                    tref_b.pk,
                    owner_pid=bystander.pid,
                    owner_kind="cli",
                    worktree_path=str(tree_b),
                    owner_start_token="darwin:1.000001",  # impossible bogus token -> simulates recycled PID
                )
                assert db.has_live_task_process(tref_b.pk) is None, "recycled PID must not look alive"
                stop_bogus = db.stop_task_processes(tref_b.pk)
                assert stop_bogus["stopped"] is False and stop_bogus["signaled_owners"] == [], stop_bogus
                assert bystander.poll() is None, "bystander process with mismatched start token must NOT be signaled!"
            finally:
                bystander.terminate()
                bystander.wait(timeout=5)

            # ------------------------------------------------------------------
            # 5. A native Herdr server is no execution fallback [distribution#execution-host].
            fake_herdr = write_exec(tmp / "fake-herdr", "#!/bin/sh\nprintf '%s\\n' called >> \"$HERDR_CALL_LOG\"\n")
            herdr_calls = tmp / "herdr-called"
            legacy_host = run_cli(
                ["run", "task-b", "--detach", *rbins, "--json"], cwd=tree_b, state_dir=sdir,
                env={"RUNWELD_HC_BIN": str(tmp / "missing-hc"), "RUNWELD_HERDR_BIN": str(fake_herdr),
                     "HERDR_CALL_LOG": str(herdr_calls)},
            )
            assert legacy_host.returncode != 0 and "hc-unavailable" in legacy_host.stderr, legacy_host
            assert not herdr_calls.exists(), "native Herdr must never be probed as an execution fallback"

            # 7. Item #6 (`build decision` validation) + Item #8 (`convention` blocks `judge verdict pass`)
            # ------------------------------------------------------------------
            tref_conv, tree_conv = _prep_build_task("feat-conv")
            bad_dec = run_cli(
                [
                    "build", "decision", "feat-conv",
                    "--from", "human",
                    "--question", "Update failing test?",
                    "--answer", "да",
                    "--why", "ok",
                    "--cost", "low",
                    "--json",
                ],
                cwd=tree_conv, state_dir=sdir, check=False,
            )
            assert bad_dec.returncode != 0 and "underspecified-decision" in (bad_dec.stderr + bad_dec.stdout), (bad_dec.returncode, bad_dec.stderr, bad_dec.stdout)

            ok_dec = json.loads(
                run_cli(
                    [
                        "build", "decision", "feat-conv",
                        "--from", "human",
                        "--context", "statusControls.test.ts asserted old label after rename in src/status.ts",
                        "--question", "Update statusControls.test.ts to match new label?",
                        "--answer", "Update statusControls.test.ts",
                        "--why", "Keep unit test aligned with approved rename",
                        "--cost", "Revert single test file if rolled back",
                        "--words", "да",
                        "--json",
                    ],
                    cwd=tree_conv, state_dir=sdir, check=True,
                ).stdout
            )
            assert ok_dec["answer"] == "Update statusControls.test.ts", ok_dec
            assert "statusControls.test.ts" in (ok_dec.get("context") or ""), ok_dec
            assert ok_dec.get("words") == "да", ok_dec

            # Complete phase 1, enter review, record checks + ONLY an open `convention` finding -> `judge verdict pass` MUST fail!
            run_cli(["build", "phase", "start", "1", "feat-conv"], cwd=tree_conv, state_dir=sdir, check=True)
            (tree_conv / "src" / "conv.py").write_text("X = 1\n", encoding="utf-8")
            git_run(["add", "src/conv.py"], cwd=tree_conv)
            git_run(["commit", "-m", "feat: add conv module"], cwd=tree_conv)
            conv_head = git_run(["rev-parse", "HEAD"], cwd=tree_conv)
            run_cli(["build", "phase", "report", "1", "feat-conv", "--became", "Added conv.py", "--commit", conv_head, "--check", "test -f src/conv.py", "passed"], cwd=tree_conv, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1", "feat-conv"], cwd=tree_conv, state_dir=sdir, check=True)
            run_cli(["review", "start", "feat-conv"], cwd=tree_conv, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "feat-conv", "--cmd", "true", "--exit", "0", "--head", conv_head], cwd=tree_conv, state_dir=sdir, check=True)
            st_conv_pre = load_state(tref_conv)
            conv_range = f"{st_conv_pre['base']}..{conv_head}"
            conv_finding = json.loads(
                run_cli(
                    [
                        "review", "finding", "feat-conv",
                        "--assignment", "cycle-1-initial",
                        "--range", conv_range,
                        "--kind", "convention",
                        "--where", "src/conv.py:1",
                        "--source", "AGENTS.md",
                        "--text", "Module must define docstring per AGENTS.md",
                        "--json",
                    ],
                    cwd=tree_conv, state_dir=sdir, check=True,
                ).stdout
            )
            run_cli(["review", "complete", "feat-conv", "--assignment", "cycle-1-initial", "--range", conv_range], cwd=tree_conv, state_dir=sdir, check=True)
            st_conv = load_state(tref_conv)
            open_conv = open_defects_and_failures(st_conv, st_conv["review"]["cycles"][-1], conv_head)
            assert any(i["id"] == conv_finding["id"] and i["kind"] == "convention" for i in open_conv), open_conv
            pass_conv = run_cli(
                [
                    "judge", "verdict", "pass", "feat-conv",
                    "--report", "Trying to pass with open convention",
                    "--predicted", "pass",
                    "--engine", "codex",
                    "--json",
                ],
                cwd=tree_conv, state_dir=sdir, check=False,
            )
            assert pass_conv.returncode != 0, f"judge verdict pass must reject open convention finding: {pass_conv.stdout} {pass_conv.stderr}"
            run_cli(["task", "cancel", "feat-conv", "--by", "Oleg", "--reason", "cleanup"], cwd=repo, state_dir=sdir, check=True)

            # ------------------------------------------------------------------
            # 8. Item #11: Cycle 2 incremental review (`prev_head..cur_head`) + fresh E2E on the new HEAD
            # ------------------------------------------------------------------
            vlog_path = tmp / "verifier-runs.log"
            if vlog_path.exists():
                vlog_path.unlink()
            c2_created = json.loads(
                run_cli(["task", "start", "feat-cycle2", "--goal", "Incremental cycle 2 verification", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            tree_c2 = Path(c2_created["worktree"])
            tdir_c2 = Path(c2_created["task_dir"])
            tref_c2 = resolve_task_ref(task_id="feat-cycle2", cwd=tree_c2)
            complete_clarify(result="Add feature() returning 42.", cwd=tree_c2, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree_c2, state_dir=sdir, check=True)
            run_cli(["plan", "start"], cwd=tree_c2, state_dir=sdir, check=True)
            (tdir_c2 / "plan.md").write_text(
                "# Cycle 2 incremental check\n\n## Phases\n\n"
                "### Phase 1: Feature\nTerritory: src/, tests/\nWaits: none\n\n"
                "## Done\n\n1. Feature responds cleanly\n",
                encoding="utf-8",
            )
            (tdir_c2 / "summary.md").write_text("One normal-gate phase for Cycle 2 verification.\n", encoding="utf-8")
            write_run_contract(tdir_c2, phase_checks={1: ["test -f src/feature.py"]}, verification={1: {
                "setup": "Use the committed feature module from the reviewed revision",
                "action": "Import feature from src.feature",
                "interactions": ["Call feature() without arguments"],
                "expected": "feature() returns the fixture value 42",
                "cleanup": "Use Python -B to leave no import cache",
                "needs": [], "mocks": [],
            }})
            run_cli(["plan", "compile"], cwd=tree_c2, state_dir=sdir, check=True)
            satisfy_baseline(cwd=tree_c2, state_dir=sdir)
            rev_c2 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree_c2, state_dir=sdir, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev_c2, "--by", "Oleg", "--words", "go"], cwd=tree_c2, state_dir=sdir, check=True)

            run_c1 = json.loads(run_cli(["run", "feat-cycle2", *rbins, "--json"], cwd=tree_c2, state_dir=sdir, check=True).stdout)
            assert run_c1["ok"] and run_c1["stage"] == "human-gate", run_c1
            v_runs_after_c1 = len([ln for ln in vlog_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) if vlog_path.exists() else 0
            assert v_runs_after_c1 == 1, f"expected verifier to run once in Cycle 1, got {v_runs_after_c1}"
            st_c1 = load_state(tref_c2)
            base_c2 = st_c1["base"]
            c1_head = st_c1["review"]["cycles"][0]["reviews"][-1]["head"]

            # Request a test-only feedback round -> Cycle 2 must review ONLY prev_head..cur_head and run E2E on the new HEAD.
            run_cli(["human-gate", "note", "add", "feat-cycle2", "--text", "Add unit test for feature", "--cause", "code-taste"], cwd=tree_c2, state_dir=sdir, check=True)
            rnd_c2 = json.loads(
                run_cli(["build", "round", "start", "feat-cycle2", "--run", *rbins, "--json"], cwd=tree_c2, state_dir=sdir, check=True).stdout
            )
            assert rnd_c2["run"] and rnd_c2["run"]["ok"] and rnd_c2["run"]["stage"] == "human-gate", rnd_c2
            st_c2 = load_state(tref_c2)
            assert len(st_c2["review"]["cycles"]) == 2, st_c2["review"]["cycles"]
            cyc2 = st_c2["review"]["cycles"][1]
            c2_head = cyc2["head"]
            assert cyc2["reviews"], cyc2
            assert cyc2["reviews"][0]["range"] == f"{c1_head}..{c2_head}", (cyc2["reviews"][0], c1_head, c2_head, base_c2)
            assert cyc2["reviews"][0]["range"] != f"{base_c2}..{c2_head}", cyc2["reviews"][0]
            v_runs_after_c2 = len([ln for ln in vlog_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) if vlog_path.exists() else 0
            assert v_runs_after_c2 == 2, f"expected fresh verification for each revision, got {v_runs_after_c2} runs"
            assert any(r.get("case") == 1 and r.get("outcome") == "passed" and r.get("head") == c2_head for r in cyc2.get("results") or []), cyc2.get("results")
            run_cli(["task", "cancel", "feat-cycle2", "--by", "Oleg", "--reason", "cleanup"], cwd=repo, state_dir=sdir, check=True)


if __name__ == "__main__":
    unittest.main()
