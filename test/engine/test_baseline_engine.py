"""Phase 2: Autonomous baseline engine, check-slot execution, verifier baseline mode, Planner repair loop, and notifications."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import stat
import tempfile
import unittest

from runweld.cli.commands import spec_plan as cli_spec_plan
from runweld.engine.next_router import build_next_payload
from runweld.engine.runner import MAX_BASELINE_PLANNER_REPAIRS, TaskOrchestrator
from runweld.engine.supervisor import run_supervised, stop_daemon
from runweld.factory.config import write_local_secrets
from runweld.state import db
from runweld.state.notifications import notifications_dir
from runweld.state.store import load_state, resolve_task_ref
from cli_helpers import (
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
)


def write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


FAKE_BASELINE_CODEX = r'''
import json, os, re, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None
is_resume = "resume" in args
resumed_sid = args[args.index("--") + 1] if (is_resume and "--" in args) else ""
prompt = sys.stdin.read()
tdir = Path(os.environ["RUNWELD_TASK_PATH"])
tid = os.environ.get("RUNWELD_TASK_ID", "")
wt = Path(os.environ["RUNWELD_WORKTREE"])
calls_log = tdir / ".fake-calls.jsonl"

def emit(obj, sid):
    text = "```json\n" + json.dumps(obj) + "\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)

role = "verifier" if ("# Baseline Preflight Verifier Brief" in prompt or "baseline_verifier" in prompt) else "planner"
with calls_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "role": role,
        "tid": tid,
        "is_resume": is_resume,
        "resumed_sid": resumed_sid,
        "prompt_excerpt": prompt[:400],
    }) + "\n")

def write_run_toml(setup_cmd="", full_cmds=None, req_cmds=None, phase_checks=None, requirements=None, verification=None, e2e=""):
    full_cmds = full_cmds or []
    req_cmds = req_cmds or []
    phase_checks = phase_checks or {}
    requirements = requirements or {}
    verification = verification or {}
    lines = [
        'profile = "test-prof"',
        "",
        "[runtime]",
        'workspace = "worktree"',
        f"setup = {json.dumps(setup_cmd)}",
        f"e2e = {json.dumps(e2e)}",
        "port = false",
        "data_dir = false",
        "env_files = []",
        "",
        "[checks]",
        f"full = {json.dumps(full_cmds)}",
        f"required = {json.dumps(req_cmds)}",
        "phase = []",
        "",
        "[checks.phases]",
    ]
    for k, v in phase_checks.items():
        lines.append(f'"{k}" = {json.dumps(v)}')
    lines.append("")
    lines.append("[checks.rationale]")
    for k in phase_checks:
        lines.append(f'"{k}" = "Scoped syntax check for Phase {k} Python modules."')
    lines.append("")
    lines.append("[requirements]")
    for k, v in requirements.items():
        lines.append(f"{k} = {json.dumps(v)}")
    lines.append("")
    for k, scen in verification.items():
        lines.append(f'[verification."{k}"]')
        for sk, sv in scen.items():
            lines.append(f"{sk} = {json.dumps(sv)}")
        lines.append("")
    lines.extend([
        "[finish]",
        'how = "ff-only"',
        'target = "main"',
        "delete_backups = true",
        "delete_branch = true",
        "",
        "[tiers.primary]",
        'provider = "codex"',
        'model = "gpt-5.4"',
        'effort = "high"',
        "",
        "[tiers.secondary]",
        'provider = "codex"',
        'model = "gpt-5.4-mini"',
        'effort = "medium"',
        "",
    ])
    (tdir / "run.toml").write_text("\n".join(lines), encoding="utf-8")

def write_plan_files(title, phase_body="Implement feature.", done_line="1. Feature works"):
    (tdir / "spec.md").write_text(f"# {title}\n\n## Why\nTest.\n\n## Spec\nnone\n", encoding="utf-8")
    (tdir / "plan.md").write_text(
        f"# Plan: {title}\n\nClarify: done\nPrototype: none\n\n"
        f"## Result\n\n{title}.\n\n## Approach\n\nDirect.\n\n## Out of scope\n\n- None\n\n"
        f"## Phases\n\n### Phase 1: Core\n{phase_body}\nTerritory: src/app.py, src/new_feature.py\nWaits: none\n\n"
        f"## Checks\n\n- `scripts/check`\n\n## Done\n\n{done_line}\n",
        encoding="utf-8",
    )
    (tdir / "summary.md").write_text(f"Summary for {title}.\n", encoding="utf-8")

if role == "verifier":
    v_count_file = tdir / ".v-count"
    v_n = (int(v_count_file.read_text()) if v_count_file.is_file() else 0) + 1
    v_count_file.write_text(str(v_n))
    sid = f"01verif00-0000-7000-8000-{v_n:012d}"
    # On task "native-ok" turn 1, verify persisted baseline status is still "running"
    # even after setup, check.sh, and phase_check steps were recorded mid-run (D10),
    # then intentionally dirty a tracked file to prove engine rejects it!
    if tid == "native-ok" and v_n == 1:
        from runweld.state.store import load_state as _load_st, resolve_task_ref as _res_ref
        _mid_st = _load_st(_res_ref(task_id=tid, project_slug="demo"))
        assert _mid_st["plan"]["baseline"]["status"] == "running", _mid_st["plan"]["baseline"]
        (wt / "src" / "app.py").write_text("DIRTY_BY_VERIFIER\n", encoding="utf-8")
        emit({
            "summary": "Checked everything.",
            "steps": [
                {"id": "requirement:cli", "status": "passed", "fault_category": None, "detail": "CLI ready", "log": "ok"},
                {"id": "verification:1", "status": "passed", "fault_category": None, "detail": "Scenario ready", "log": "ok"},
                {"id": "e2e", "status": "passed", "fault_category": None, "detail": "E2E ready", "log": "ok"},
            ],
        }, sid=sid)
    elif tid == "native-ok" and v_n == 2:
        assert "must not modify tracked repository files" in prompt, prompt
        subprocess.run(["git", "checkout", "--", "src/app.py"], cwd=wt, check=True)
        emit({
            "summary": "Restored tracked files and verified baseline readiness.",
            "steps": [
                {"id": "requirement:cli", "status": "passed", "fault_category": None, "detail": "CLI ready", "log": "cli ok"},
                {"id": "verification:1", "status": "passed", "fault_category": None, "detail": "Scenario ready", "log": "verify ok"},
                {"id": "e2e", "status": "passed", "fault_category": None, "detail": "E2E ready", "log": "e2e ok"},
            ],
        }, sid=sid)
    else:
        # Generic passing verifier for any expected steps mentioned in prompt
        step_ids = re.findall(r"^### `([^`]+)`", prompt, re.M)
        emit({
            "summary": "Verified baseline steps.",
            "steps": [
                {"id": s, "status": "passed", "fault_category": None, "detail": f"{s} ready", "log": f"{s} ok"}
                for s in step_ids
            ],
        }, sid=sid)
    sys.exit(0)

# Planner turns
p_count_file = tdir / ".p-count"
p_n = (int(p_count_file.read_text()) if p_count_file.is_file() else 0) + 1
p_count_file.write_text(str(p_n))
planner_sid = f"01plan000-0000-7000-8000-{tid[:6].encode().hex()[:12]}"

if tid == "native-ok":
    write_plan_files("Native Baseline OK")
    write_run_toml(
        setup_cmd="./scripts/setup.sh",
        full_cmds=["./scripts/check.sh"],
        req_cmds=["./scripts/check.sh"],
        phase_checks={1: ["python3 -m py_compile src/app.py", "python3 -m py_compile src/new_feature.py"]},
        requirements={"cli": "Verify python3 is available"},
        verification={
            "1": {
                "setup": "Clean base",
                "action": "Run check",
                "interactions": ["Check output"],
                "expected": "Exits 0",
                "cleanup": "Remove temporary files created during check",
                "needs": ["cli"],
                "mocks": [],
            }
        },
        e2e="./scripts/e2e.sh",
    )
    emit({"reply": "Plan ready for baseline.", "action": "ready_for_plan_gate", "no_spec_changes": True}, sid=planner_sid)

elif tid in ("repair-native", "repair-import"):
    if p_n == 1:
        write_plan_files("Config Repair Task", done_line="1. Check passes — you check")
        write_run_toml(
            full_cmds=["./scripts/check.sh", "./scripts/does-not-exist.sh"],
            req_cmds=["./scripts/check.sh"],
            phase_checks={1: ["python3 -m py_compile src/app.py"]},
        )
        emit({"reply": "Drafted plan (with broken check).", "action": "ready_for_plan_gate", "no_spec_changes": True}, sid=planner_sid)
    else:
        # Must NOT mention numeric repair cap in the baseline repair instructions
        assert "MAX_BASELINE_PLANNER_REPAIRS" not in prompt, prompt
        repair_section = prompt.split("Baseline preflight on the clean", 1)[1].split("Fix the broken", 1)[0]
        assert "attempt" not in repair_section.lower() and "limit" not in repair_section.lower(), repair_section
        assert "does-not-exist.sh" in prompt, prompt
        write_run_toml(
            full_cmds=["./scripts/check.sh"],
            req_cmds=["./scripts/check.sh"],
            phase_checks={1: ["python3 -m py_compile src/app.py"]},
        )
        emit({"reply": "Repaired broken run.toml command.", "action": "ready_for_plan_gate", "no_spec_changes": True}, sid=planner_sid)

elif tid in ("repair-exhausted", "repair-exhausted-direct"):
    write_plan_files("Exhausted Repair Task", done_line="1. Check passes — you check")
    write_run_toml(
        full_cmds=["./scripts/still-missing.sh"],
        req_cmds=["./scripts/still-missing.sh"],
        phase_checks={1: ["python3 -m py_compile src/app.py"]},
    )
    emit({"reply": f"Attempt {p_n} still broken.", "action": "ready_for_plan_gate", "no_spec_changes": True}, sid=planner_sid)

elif tid == "base-failure":
    write_plan_files("Base Failure Task", done_line="1. Check passes — you check")
    write_run_toml(
        full_cmds=["./scripts/failing-base.sh"],
        req_cmds=["./scripts/failing-base.sh"],
        phase_checks={1: ["python3 -m py_compile src/app.py"]},
    )
    emit({"reply": "Plan ready.", "action": "ready_for_plan_gate", "no_spec_changes": True}, sid=planner_sid)

else:
    raise RuntimeError(f"Unhandled tid={tid!r} p_n={p_n}")
'''


class TestRunweldBaselineEngine(unittest.TestCase):
    def test_baseline_engine_lifecycle(self) -> None:
        assert MAX_BASELINE_PLANNER_REPAIRS == 2

        with tempfile.TemporaryDirectory(prefix="runweld-baseline-engine-") as tmp_str:
            tmp = Path(tmp_str).resolve()
            sdir = init_state_env(tmp)
            fake_codex = write_exec(tmp / "fake-codex", FAKE_BASELINE_CODEX)
            secret_val = "SUPER_SECRET_BASELINE_TOKEN_42"

            repo = make_repo(tmp)
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (repo / "scripts").mkdir(exist_ok=True)
            write_exec(
                repo / "scripts" / "setup.sh",
                'import os; print("setup ran with secret=" + os.environ.get("API_SECRET", ""))\n',
            )
            write_exec(
                repo / "scripts" / "check.sh",
                'import os; print("check ok secret=" + os.environ.get("API_SECRET", ""))\n',
            )
            write_exec(
                repo / "scripts" / "e2e.sh",
                'print("e2e ok")\n',
            )
            write_exec(
                repo / "scripts" / "failing-base.sh",
                'import os, sys; print("base test failed with secret=" + os.environ.get("API_SECRET", "")); sys.exit(1)\n',
            )
            git_run(["add", "-A"], cwd=repo)
            git_run(["commit", "-m", "add fixture scripts"], cwd=repo)

            onboard_repo(repo, state_dir=sdir, factory_name="personal", slug="demo")
            run_cli(
                [
                    "profile", "add", "test-prof", "--factory", "personal",
                    "--primary", "gpt-5.4", "--primary-provider", "codex", "--primary-effort", "high",
                    "--secondary", "gpt-5.4-mini", "--secondary-provider", "codex", "--secondary-effort", "medium",
                ],
                cwd=repo, state_dir=sdir, check=True,
            )

            orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)})

            def make_plan_task(tid: str):
                run_cli(["task", "start", tid, "--goal", "Goal for " + tid, "--profile", "test-prof"], cwd=repo, state_dir=sdir, check=True)
                complete_clarify(tid, result="Settled", cwd=repo, state_dir=sdir)
                run_cli(["prototype", "skip", tid, "--by", "Human", "--words", "skip"], cwd=repo, state_dir=sdir, check=True)
                tref = resolve_task_ref(task_id=tid, project_slug="demo")
                write_local_secrets(tref.project, env={"API_SECRET": secret_val})
                return tref

            # -------------------------------------------------------------------------
            # 1. Native autonomous plan: setup + check slots + not_applicable + fresh
            #    Secondary verifier with tracked-file immutability + secret redaction
            # -------------------------------------------------------------------------
            tref_ok = make_plan_task("native-ok")
            res_ok = asyncio.run(orch.drive_task(tref_ok))
            assert res_ok["ok"] is True, res_ok
            assert res_ok["outcome"] == "waiting_human", res_ok
            assert res_ok["ready_for_approval"] is True, res_ok
            assert res_ok.get("revision"), res_ok
            bl_ok = res_ok["baseline"]
            assert bl_ok["status"] == "passed", bl_ok
            assert bl_ok["blocks_approval"] is False, bl_ok

            steps_by_kind: dict[str, list[dict]] = {s["kind"]: [] for s in bl_ok["steps"]}
            for s in bl_ok["steps"]:
                steps_by_kind[s["kind"]].append(s)
            assert [s["status"] for s in steps_by_kind["setup"]] == ["passed"]
            assert [s["status"] for s in steps_by_kind["check"]] == ["passed"]
            phase_statuses = {s["command"]: s["status"] for s in steps_by_kind["phase_check"]}
            assert phase_statuses["python3 -m py_compile src/app.py"] == "passed", phase_statuses
            assert phase_statuses["python3 -m py_compile src/new_feature.py"] == "not_applicable", phase_statuses
            assert [s["status"] for s in steps_by_kind["requirement"]] == ["passed"]
            assert [s["status"] for s in steps_by_kind["verification"]] == ["passed"]
            assert [s["status"] for s in steps_by_kind["e2e"]] == ["passed"]

            # Verify secret redaction in ALL baseline logs
            bl_logs = list((tref_ok.task_dir / "logs").glob("baseline-*.log"))
            assert bl_logs, "expected baseline logs under <task>/logs/"
            for lp in bl_logs:
                txt = lp.read_text(encoding="utf-8")
                assert secret_val not in txt, f"secret leaked in {lp}: {txt}"
            # Confirm setup/check logs actually redacted the secret
            setup_log = next(s["log_path"] for s in steps_by_kind["setup"])
            assert "[redacted]" in Path(setup_log).read_text(encoding="utf-8")

            # Verify verifier used Secondary tier and ran twice (turn 1 rejected for dirtying tracked file, turn 2 succeeded)
            atts_ok = db.list_attempts(tref_ok.pk)
            v_atts = [a for a in atts_ok if a["role"] == "verifier" and a["stage"] == "plan"]
            assert len(v_atts) == 2, v_atts
            assert v_atts[0]["status"] == "failed" and v_atts[1]["status"] == "done"
            assert v_atts[1]["model"] == "gpt-5.4-mini", v_atts[1]

            # Verify check attempts ran in stage="plan" and review.cycles is untouched
            st_ok = load_state(tref_ok)
            assert st_ok["review"]["cycles"] == []
            check_atts = [a for a in atts_ok if a["provider"] == "shell" and a["stage"] == "plan"]
            assert len(check_atts) == 2, check_atts  # check.sh + py_compile src/app.py (NOT new_feature.py)
            assert all(a["applied_at"] for a in check_atts)

            # -------------------------------------------------------------------------
            # 2. Resume reuse: calling drive_baseline and drive_task again runs ZERO new steps
            # -------------------------------------------------------------------------
            att_count_before = len(db.list_attempts(tref_ok.pk))
            res_reuse_bl = asyncio.run(orch.drive_baseline(tref_ok))
            assert res_reuse_bl["ok"] is True and res_reuse_bl["baseline"]["status"] == "passed"
            res_reuse_task = asyncio.run(orch.drive_task(tref_ok))
            assert res_reuse_task["ok"] is True and res_reuse_task["ready_for_approval"] is True
            assert len(db.list_attempts(tref_ok.pk)) == att_count_before, "resume should reuse valid baseline steps"

            # Approve plan and verify Review still requires fresh checks on changed HEAD
            rev_ok = res_ok["revision"]
            run_cli(
                ["plan", "approve", "native-ok", "--revision", rev_ok, "--by", "Human", "--words", "Ship it"],
                cwd=repo, state_dir=sdir, check=True,
            )
            st_build = load_state(tref_ok)
            assert st_build["stage"] == "build"
            assert st_build["review"]["cycles"] == []

            # -------------------------------------------------------------------------
            # 3. config_error auto-repair loop (native) + selective re-check
            # -------------------------------------------------------------------------
            tref_rep = make_plan_task("repair-native")
            res_rep = asyncio.run(orch.drive_task(tref_rep))
            assert res_rep["ok"] is True, res_rep
            assert res_rep["ready_for_approval"] is True, res_rep
            assert res_rep["baseline"]["status"] == "passed", res_rep["baseline"]
            st_rep = load_state(tref_rep)
            assert st_rep["plan"]["baseline"]["repair_attempts"] == 1
            # check.sh passed on pass 1 and must NOT have been re-run on pass 2!
            rep_check_atts = [a for a in db.list_attempts(tref_rep.pk) if a["provider"] == "shell" and a["stage"] == "plan"]
            check_sh_runs = [a for a in rep_check_atts if "check.sh" in (a.get("model") or "")]
            assert len(check_sh_runs) == 1, f"expected check.sh to be reused without re-run, got {check_sh_runs}"
            # Hot planner resumed its session on repair turn 2
            calls_rep = [json.loads(line) for line in (tref_rep.task_dir / ".fake-calls.jsonl").read_text().splitlines()]
            planner_calls = [c for c in calls_rep if c["role"] == "planner"]
            assert len(planner_calls) == 2 and planner_calls[1]["is_resume"] is True, planner_calls

            # -------------------------------------------------------------------------
            # 4. config_error auto-repair loop on `plan import`
            # -------------------------------------------------------------------------
            run_cli(["task", "start", "repair-import", "--goal", "Imported plan task", "--profile", "test-prof"], cwd=repo, state_dir=sdir, check=True)
            ext_plan = tmp / "external-plan.md"
            ext_plan.write_text("# External Plan\n\nBuild core module.\n", encoding="utf-8")
            run_cli(["plan", "import", "repair-import", "--plan", str(ext_plan)], cwd=repo, state_dir=sdir, check=True)
            tref_imp = resolve_task_ref(task_id="repair-import", project_slug="demo")
            res_imp = asyncio.run(orch.drive_task(tref_imp, prep=True))
            assert res_imp["ok"] is True, res_imp
            assert res_imp["ready_for_approval"] is True, res_imp
            assert res_imp["baseline"]["status"] == "passed", res_imp["baseline"]
            assert load_state(tref_imp)["plan"]["baseline"]["repair_attempts"] == 1

            # -------------------------------------------------------------------------
            # 5. Exhausted repair cap (MAX_BASELINE_PLANNER_REPAIRS = 2) -> durable notice + checkpoint
            # -------------------------------------------------------------------------
            tref_exh = make_plan_task("repair-exhausted")
            res_exh = asyncio.run(orch.drive_task(tref_exh))
            assert res_exh["outcome"] == "waiting_human", res_exh
            assert res_exh["ready_for_approval"] is False, res_exh
            assert res_exh.get("revision") is None, res_exh
            assert res_exh["checkpoint"] == "baseline-preflight", res_exh
            assert load_state(tref_exh)["plan"]["baseline"]["repair_attempts"] == 2
            calls_exh = [json.loads(line) for line in (tref_exh.task_dir / ".fake-calls.jsonl").read_text().splitlines()]
            # 1 initial draft + 2 repairs = 3 planner calls total
            assert len([c for c in calls_exh if c["role"] == "planner"]) == 3, calls_exh
            exh_notices = list(notifications_dir(tref_exh).glob("*.json"))
            assert exh_notices, "expected durable operator notice when repairs exhausted"
            exh_notice_bodies = [json.loads(p.read_text()) for p in exh_notices]
            assert any("exhausted" in n.get("cause", "").lower() for n in exh_notice_bodies), exh_notice_bodies

            # -------------------------------------------------------------------------
            # 6. Mandatory base_failure -> immediate notice (no repair loop), checkpoint,
            #    blocked approval, supervisor baseline_only=True, and accept unlock
            # -------------------------------------------------------------------------
            tref_fail = make_plan_task("base-failure")
            res_fail = asyncio.run(orch.drive_task(tref_fail))
            assert res_fail["outcome"] == "waiting_human", res_fail
            assert res_fail["ready_for_approval"] is False, res_fail
            assert res_fail.get("revision") is None, res_fail
            assert res_fail["checkpoint"] == "baseline-preflight", res_fail
            assert res_fail["baseline"]["status"] == "failed", res_fail["baseline"]
            # Must NOT have looped back to Planner (only 1 planner call)
            calls_fail = [json.loads(line) for line in (tref_fail.task_dir / ".fake-calls.jsonl").read_text().splitlines()]
            assert len([c for c in calls_fail if c["role"] == "planner"]) == 1, calls_fail

            # Durable notification exists, has secret-free log path, and does NOT leak secret
            fail_notices = [json.loads(p.read_text()) for p in notifications_dir(tref_fail).glob("*.json")]
            blocked_notices = [n for n in fail_notices if n.get("outcome") == "blocked"]
            assert blocked_notices, fail_notices
            cause_txt = blocked_notices[0]["cause"]
            assert "baseline-" in cause_txt and ".log" in cause_txt, cause_txt
            assert secret_val not in cause_txt, cause_txt
            assert "runweld plan baseline run base-failure" in blocked_notices[0]["next_action"]
            assert "runweld plan baseline accept base-failure" in blocked_notices[0]["next_action"]

            # `next` and `classify_task_status` surface baseline-preflight checkpoint cleanly
            nxt = build_next_payload(task_id="base-failure", project_slug="demo")
            assert nxt["display_status"]["checkpoint"] == "baseline-preflight", nxt["display_status"]
            assert nxt["display_status"]["state"] == "waiting", nxt["display_status"]
            assert nxt["context"]["plan_baseline"]["status"] == "failed"

            # Exercise supervisor.run_supervised(..., baseline_only=True) through daemon
            try:
                sup_res = run_supervised(
                    tref_fail,
                    detach=False,
                    baseline_only=True,
                    runner_bins={"codex": str(fake_codex)},
                )
                assert sup_res["outcome"] == "waiting_human", sup_res
                assert sup_res["checkpoint"] == "baseline-preflight", sup_res
                assert sup_res["baseline"]["status"] == "failed", sup_res

                # Exercise CLI `runweld plan baseline run` wiring (Phase 4)
                cli_bl = run_cli(
                    ["plan", "baseline", "run", "base-failure", "--runner-bin", f"codex={fake_codex}", "--json"],
                    cwd=repo, state_dir=sdir, check=True,
                )
                cli_bl_data = json.loads(cli_bl.stdout)
                assert cli_bl_data["outcome"] == "waiting_human", cli_bl_data
                assert cli_bl_data["checkpoint"] == "baseline-preflight", cli_bl_data
                assert cli_bl_data["baseline"]["status"] == "failed", cli_bl_data
            finally:
                stop_daemon()

            # Exercise `runweld task status` baseline display and log links (Phase 4)
            st_text = run_cli(["task", "status", "base-failure"], cwd=repo, state_dir=sdir, check=True).stdout
            assert "Baseline: failed" in st_text, st_text
            assert "baseline-" in st_text and ".log" in st_text, st_text
            st_json = json.loads(run_cli(["task", "status", "base-failure", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert st_json["baseline"]["status"] == "failed", st_json.get("baseline")

            # Verify spec_plan CLI handler exports (Phase 4)
            for export_name in (
                "cmd_plan_baseline_status",
                "cmd_plan_baseline_run",
                "cmd_plan_baseline_record",
                "cmd_plan_baseline_accept",
            ):
                assert callable(getattr(cli_spec_plan, export_name, None)), export_name

            # Accept known failure -> unlocks approval while keeping step status = failed
            failed_step_id = res_fail["baseline"]["failed_steps"][0]
            run_cli(
                [
                    "plan", "baseline", "accept", "base-failure",
                    "--step", failed_step_id,
                    "--reason", "Known flaky base test tracked in #123",
                    "--by", "Human",
                    "--words", "Proceed despite known base failure",
                ],
                cwd=repo, state_dir=sdir, check=True,
            )
            rev_res = run_cli(["plan", "review", "base-failure", "--json"], cwd=repo, state_dir=sdir, check=True)
            rev_data = json.loads(rev_res.stdout)
            assert rev_data["baseline"]["status"] == "passed_with_accepted_failures"
            assert rev_data.get("approve_command"), rev_data
            run_cli(
                ["plan", "approve", "base-failure", "--revision", rev_data["revision"], "--by", "Human", "--words", "Approved"],
                cwd=repo, state_dir=sdir, check=True,
            )
            assert load_state(tref_fail)["stage"] == "build"

            def write_custom_run_toml(task_dir: Path, *, full_cmds: list[str], req_cmds: list[str], phase_checks: dict, setup: str = "") -> None:
                lines = [
                    'profile = "test-prof"',
                    "",
                    "[runtime]",
                    f"setup = {json.dumps(setup)}",
                    'workspace = "worktree"',
                    "port = false",
                    "data_dir = false",
                    "env_files = []",
                    "",
                    "[checks]",
                    f"full = {json.dumps(full_cmds)}",
                    f"required = {json.dumps(req_cmds)}",
                    "phase = []",
                    "",
                    "[checks.phases]",
                ]
                for k, v in phase_checks.items():
                    lines.append(f'"{k}" = {json.dumps(v)}')
                lines.append("")
                lines.append("[checks.rationale]")
                for k in phase_checks:
                    lines.append(f'"{k}" = "Scoped syntax check for Phase {k} Python modules."')
                lines.extend([
                    "",
                    "[finish]",
                    'how = "ff-only"',
                    'target = "main"',
                    "delete_backups = true",
                    "delete_branch = true",
                    "",
                    "[tiers.primary]",
                    'provider = "codex"',
                    'model = "gpt-5.4"',
                    'effort = "high"',
                    "",
                    "[tiers.secondary]",
                    'provider = "codex"',
                    'model = "gpt-5.4-mini"',
                    'effort = "medium"',
                    "",
                ])
                (task_dir / "run.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

            # -------------------------------------------------------------------------
            # 7. D2: Direct preflight config_error on already-compiled plan preserves
            #    repair_attempts (cap=2) and does not pollute plan.qa with Human input
            # -------------------------------------------------------------------------
            tref_d2 = make_plan_task("repair-exhausted-direct")
            (tref_d2.task_dir / "plan.md").write_text(
                "# Direct Exhausted\n\n## Result\n\nDirect repair test.\n\n## Phases\n\n"
                "### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\nUpdate `src/app.py`.\n\n"
                "## Done\n\n1. Check passes — you check\n",
                encoding="utf-8",
            )
            (tref_d2.task_dir / "summary.md").write_text("Direct repair test.\n", encoding="utf-8")
            write_custom_run_toml(
                tref_d2.task_dir,
                full_cmds=["./scripts/does-not-exist.sh"],
                req_cmds=["./scripts/does-not-exist.sh"],
                phase_checks={1: ["python3 -m py_compile src/app.py"]},
            )
            run_cli(["plan", "compile", "repair-exhausted-direct"], cwd=repo, state_dir=sdir, check=True)
            res_d2 = asyncio.run(orch.drive_task(tref_d2))
            assert res_d2["outcome"] == "waiting_human", res_d2
            st_d2 = load_state(tref_d2)
            assert st_d2["plan"]["baseline"]["repair_attempts"] == 2, st_d2["plan"]["baseline"]
            assert st_d2["plan"].get("qa", []) == [], f"internal repair prompt leaked into plan.qa: {st_d2['plan'].get('qa')}"
            d2_calls = [json.loads(line) for line in (tref_d2.task_dir / ".fake-calls.jsonl").read_text().splitlines()]
            d2_planner_calls = [c for c in d2_calls if c["role"] == "planner"]
            assert len(d2_planner_calls) == 2, f"expected exactly 2 repair turns, got {len(d2_planner_calls)}"

            # -------------------------------------------------------------------------
            # 8. D3: Cancelled or errored _run_baseline_preflight clears "running" status
            # -------------------------------------------------------------------------
            tref_d3 = make_plan_task("cancel-running")
            (tref_d3.task_dir / "plan.md").write_text(
                "# Cancel Running\n\n## Result\n\nCancel test.\n\n## Phases\n\n"
                "### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\nUpdate `src/app.py`.\n\n"
                "## Done\n\n1. Check passes — you check\n",
                encoding="utf-8",
            )
            (tref_d3.task_dir / "summary.md").write_text("Cancel test.\n", encoding="utf-8")
            write_custom_run_toml(
                tref_d3.task_dir,
                full_cmds=["./scripts/check.sh"],
                req_cmds=["./scripts/check.sh"],
                phase_checks={1: ["python3 -m py_compile src/app.py"]},
            )
            run_cli(["plan", "compile", "cancel-running"], cwd=repo, state_dir=sdir, check=True)
            cancel_ev = asyncio.Event()
            cancel_ev.set()
            res_d3_cancel = asyncio.run(orch._run_baseline_preflight(tref_d3, cancel_event=cancel_ev))
            assert res_d3_cancel["stopped"] is True, res_d3_cancel
            assert load_state(tref_d3)["plan"]["baseline"]["status"] != "running", load_state(tref_d3)["plan"]["baseline"]

            # -------------------------------------------------------------------------
            # 9. D4: Invalidated setup step re-runs even when alloc.setup_done was True
            # -------------------------------------------------------------------------
            setup_marker = tref_d3.worktree / ".setup-run-count"
            write_exec(
                repo / "scripts" / "counting-setup.sh",
                'from pathlib import Path\np = Path(".setup-run-count")\nn = int(p.read_text()) if p.exists() else 0\np.write_text(str(n + 1))\n',
            )
            git_run(["add", "scripts/counting-setup.sh"], cwd=repo)
            git_run(["commit", "-m", "add counting setup script"], cwd=repo)
            new_head = git_run(["rev-parse", "HEAD"], cwd=repo).strip()
            git_run(["reset", "--hard", new_head], cwd=tref_d3.worktree)
            run_cli(["plan", "base", new_head, "cancel-running"], cwd=repo, state_dir=sdir, check=True)
            write_custom_run_toml(
                tref_d3.task_dir,
                full_cmds=["./scripts/check.sh"],
                req_cmds=["./scripts/check.sh"],
                phase_checks={1: ["python3 -m py_compile src/app.py"]},
                setup="./scripts/counting-setup.sh",
            )
            res_d4_1 = asyncio.run(orch.drive_baseline(tref_d3))
            assert res_d4_1["ok"] is True, res_d4_1
            assert setup_marker.read_text().strip() == "1"
            assert load_state(tref_d3)["alloc"]["setup_done"] is True
            # Advance base -> setup invalidates and MUST re-run despite alloc.setup_done == True
            (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=repo)
            git_run(["commit", "-m", "advance base for setup rerun"], cwd=repo)
            new_head2 = git_run(["rev-parse", "HEAD"], cwd=repo).strip()
            git_run(["reset", "--hard", new_head2], cwd=tref_d3.worktree)
            run_cli(["plan", "base", new_head2, "cancel-running"], cwd=repo, state_dir=sdir, check=True)
            res_d4_2 = asyncio.run(orch.drive_baseline(tref_d3))
            assert res_d4_2["ok"] is True, res_d4_2
            assert setup_marker.read_text().strip() == "2", "invalidated setup must re-run on new base"


if __name__ == "__main__":
    unittest.main()
