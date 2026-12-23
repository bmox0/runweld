"""Phase 3: Read-only dashboard Baseline Preflight view and symlink-safe log inspection."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

from runweld.factory.config import write_local_secrets
from runweld.state.store import resolve_task_ref
from runweld.ui.server import create_ui_server
from runweld.ui.snapshot import build_global_snapshot
from runweld.workflow import baseline as wf_baseline
from cli_helpers import complete_clarify, git_run, make_repo, onboard_repo, run_cli, write_run_contract


def http_get_json(base_url: str, path: str, *, method: str = "GET") -> tuple[int, dict[str, str], dict]:
    req = urllib.request.Request(f"{base_url}{path}", method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return err.code, dict(err.headers), body


def find_task(snapshot: dict, task_id: str) -> dict:
    for proj in snapshot.get("projects") or []:
        for t in proj.get("tasks") or []:
            if t.get("id") == task_id:
                return t
    raise AssertionError(f"task {task_id!r} not found in snapshot")


class TestRunweldBaselineUi(unittest.TestCase):
    def test_baseline_preflight_ui_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-baseline-p3-ui-") as tmp:
            root = Path(tmp).resolve()
            state_dir = root / "state"
            env_patch = {
                "RUNWELD_STATE_DIR": str(state_dir),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            with mock.patch.dict(os.environ, env_patch):
                repo = make_repo(root, "repo")
                (repo / "scripts" / "check").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (repo / "scripts" / "check").chmod(0o755)
                (repo / "scripts" / "test").write_text('#!/bin/sh\ntest -f "$1"\n', encoding="utf-8")
                (repo / "scripts" / "test").chmod(0o755)
                (repo / "src" / "existing.py").write_text("VALUE = 1\n", encoding="utf-8")
                (repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
                git_run(["add", "."], cwd=repo)
                git_run(["commit", "-m", "add scripts, existing src, and lockfile"], cwd=repo)

                onboard_repo(repo, factory_name="personal", slug="demo", state_dir=state_dir)
                run_cli(
                    ["task", "start", "ui-bl", "--goal", "Inspect baseline preflight in UI", "--project", "personal/demo"],
                    cwd=repo,
                    state_dir=state_dir,
                    check=True,
                )
                complete_clarify("ui-bl", result="Ready for plan and baseline preflight.", cwd=repo, state_dir=state_dir)
                run_cli(
                    ["prototype", "skip", "ui-bl", "--project", "personal/demo", "--by", "Alice", "--words", "skip prototype"],
                    cwd=repo,
                    state_dir=state_dir,
                    check=True,
                )

                tref = resolve_task_ref(factory_name="personal", project_slug="demo", task_id="ui-bl")
                secret_val = "UI_SUPER_SECRET_TOKEN_424242"
                write_local_secrets(tref.project, env={"API_TOKEN": secret_val})

                # Draft plan.md, summary.md, and run.toml with a full check, runtime url, and phase_checks (excluded from baseline)
                (tref.task_dir / "plan.md").write_text(
                    "# Plan: Baseline UI\n\n"
                    "## Result\n\n"
                    "Expose baseline preflight in dashboard.\n\n"
                    "## Phases\n\n"
                    "### Phase 1: Add new module\n"
                    "Territory: src/planned_new.py\n"
                    "Waits: none\n\n"
                    "Create `src/planned_new.py`.\n\n"
                    "## Done\n\n"
                    "1. Baseline card renders runtime and check status in UI.\n",
                    encoding="utf-8",
                )
                (tref.task_dir / "summary.md").write_text("Summary of baseline UI plan.\n", encoding="utf-8")
                run_toml_text = (tref.task_dir / "run.toml").read_text(encoding="utf-8")
                run_toml_text = run_toml_text.replace("[runtime]\n", '[runtime]\nurl = "http://127.0.0.1:4173"\n', 1)
                (tref.task_dir / "run.toml").write_text(run_toml_text, encoding="utf-8")
                write_run_contract(
                    tref.task_dir,
                    phase_checks={1: ["scripts/test src/planned_new.py"]},
                    rationales={1: "Verify the planned new module created by Phase 1."},
                )
                run_cli(["plan", "compile", "ui-bl", "--project", "personal/demo"], cwd=repo, state_dir=state_dir, check=True)

                # 1. Verify build_global_snapshot does NOT spawn tool-version probe subprocesses
                with mock.patch.object(
                    wf_baseline,
                    "_probe_tool_version",
                    side_effect=AssertionError("UI snapshot polling must never spawn tool-version subprocesses"),
                ):
                    snap0, _etag0 = build_global_snapshot()

                t0 = find_task(snap0, "ui-bl")
                assert "baseline" in t0["plan"], f"plan.baseline missing from snapshot: {t0['plan'].keys()}"
                bl0 = t0["plan"]["baseline"]
                assert bl0["status"] == "pending", bl0
                assert bl0["blocks_approval"] is True, bl0
                assert bl0["env"]["probed_tools"] is False, bl0
                assert t0["plan"]["ready_for_approval"] is False, t0["plan"]
                assert t0["plan"]["review_revision"] is None, t0["plan"]

                # Find step IDs (no phase_check or verification steps; runtime step present)
                assert all(s["kind"] not in ("phase_check", "verification") for s in bl0["steps"]), bl0["steps"]
                assert all(
                    not ({"phase", "case", "missing_targets", "missing_runner"} & set(s))
                    for s in bl0["steps"]
                ), bl0["steps"]
                check_step = next(s for s in bl0["steps"] if s["kind"] == "check")
                runtime_step = next(s for s in bl0["steps"] if s["kind"] == "runtime")
                other_steps = [s for s in bl0["steps"] if s["id"] not in (check_step["id"], runtime_step["id"])]

                # 2. Record failed check (with secret in log and detail), passing runtime step, and passing other steps
                for step in other_steps:
                    run_cli(
                        [
                            "plan", "baseline", "record", "ui-bl",
                            "--project", "personal/demo",
                            "--step", step["id"],
                            "--status", "passed",
                            "--exit-code", "0",
                        ],
                        cwd=repo,
                        state_dir=state_dir,
                        check=True,
                    )
                run_cli(
                    [
                        "plan", "baseline", "record", "ui-bl",
                        "--project", "personal/demo",
                        "--step", check_step["id"],
                        "--status", "failed",
                        "--fault", "base_failure",
                        "--exit-code", "1",
                        "--detail", f"Check failed with token={secret_val}",
                        "--log-text", f"FAIL: assertion failed (API_TOKEN={secret_val})\n",
                    ],
                    cwd=repo,
                    state_dir=state_dir,
                    check=True,
                )
                run_cli(
                    [
                        "plan", "baseline", "record", "ui-bl",
                        "--project", "personal/demo",
                        "--step", runtime_step["id"],
                        "--status", "passed",
                        "--detail", "Target URL responded HTTP 200",
                    ],
                    cwd=repo,
                    state_dir=state_dir,
                    check=True,
                )

                # Plant an external secret file and a symlink inside <task>/logs/baseline-escape.log
                outside_secret = root / "outside-secret.txt"
                outside_secret.write_text("OUTSIDE_SECRET_DO_NOT_SERVE\n", encoding="utf-8")
                symlink_log = tref.task_dir / "logs" / "baseline-escape.log"
                symlink_log.symlink_to(outside_secret)

                # Start loopback UI server on ephemeral port 0
                server = create_ui_server(port=0)
                port = server.server_port
                base_url = f"http://127.0.0.1:{port}"
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    # 2a. Failed state via GET /api/state (with zero subprocess probes)
                    with mock.patch.object(
                        wf_baseline,
                        "_probe_tool_version",
                        side_effect=AssertionError("GET /api/state must never spawn tool-version subprocesses"),
                    ):
                        status, _hdrs, state_payload = http_get_json(base_url, "/api/state")
                    assert status == 200
                    assert secret_val not in json.dumps(state_payload), "secret leaked in /api/state"

                    t_fail = find_task(state_payload, "ui-bl")
                    bl_fail = t_fail["plan"]["baseline"]
                    assert bl_fail["status"] == "failed", bl_fail
                    assert bl_fail["blocks_approval"] is True, bl_fail
                    assert t_fail["plan"]["review_revision"] is None, t_fail["plan"]
                    assert bl_fail["base_short"] == t_fail["base"], bl_fail
                    assert bl_fail["env"]["tools"], "persisted tool versions must be exposed in snapshot"

                    rec_check = next(s for s in bl_fail["steps"] if s["id"] == check_step["id"])
                    rec_runtime = next(s for s in bl_fail["steps"] if s["id"] == runtime_step["id"])
                    assert rec_check["status"] == "failed", rec_check
                    assert rec_check["fault_category"] == "base_failure", rec_check
                    assert rec_check["log_available"] is True, rec_check
                    assert isinstance(rec_check["log_evidence_id"], str) and rec_check["log_evidence_id"].startswith("plan:logs/baseline-"), rec_check
                    assert "[redacted]" in (rec_check["detail"] or ""), rec_check
                    assert secret_val not in (rec_check["detail"] or ""), rec_check
                    assert rec_runtime["status"] == "passed", rec_runtime
                    assert rec_runtime["kind"] == "runtime", rec_runtime

                    # 2b. /api/task/evidence registers real baseline-*.log under plan and rejects symlinks
                    q_cat = urllib.parse.urlencode({"task": "ui-bl", "project": "personal/demo"})
                    status, _hdrs, catalog = http_get_json(base_url, f"/api/task/evidence?{q_cat}")
                    assert status == 200, catalog
                    plan_ev_ids = {item["id"] for item in catalog["evidence"]["plan"]}
                    assert rec_check["log_evidence_id"] in plan_ev_ids, plan_ev_ids
                    assert "plan:logs/baseline-escape.log" not in plan_ev_ids, "symlink baseline log must not be indexed"

                    # 2c. /api/evidence serves real redacted baseline log and rejects symlink + write methods
                    q_log = urllib.parse.urlencode({"task": "ui-bl", "project": "personal/demo", "id": rec_check["log_evidence_id"]})
                    status, _hdrs, log_resp = http_get_json(base_url, f"/api/evidence?{q_log}")
                    assert status == 200, log_resp
                    assert "FAIL: assertion failed" in log_resp["text"], log_resp
                    assert "[redacted]" in log_resp["text"], log_resp
                    assert secret_val not in log_resp["text"], "secret leaked in /api/evidence"

                    q_sym = urllib.parse.urlencode({"task": "ui-bl", "project": "personal/demo", "id": "plan:logs/baseline-escape.log"})
                    status, _hdrs, sym_resp = http_get_json(base_url, f"/api/evidence?{q_sym}")
                    assert status == 404, (status, sym_resp)
                    assert "OUTSIDE_SECRET_DO_NOT_SERVE" not in json.dumps(sym_resp)

                    status, _hdrs, _ = http_get_json(base_url, f"/api/evidence?{q_log}", method="POST")
                    assert status == 405, status

                    # 3. Accept known failure -> passed_with_accepted_failures unlocks review_revision, keeps step status=failed
                    run_cli(
                        [
                            "plan", "baseline", "accept", "ui-bl",
                            "--project", "personal/demo",
                            "--step", check_step["id"],
                            "--reason", "Known flaky check on base",
                            "--by", "Alice",
                            "--words", "Proceed despite known base failure",
                        ],
                        cwd=repo,
                        state_dir=state_dir,
                        check=True,
                    )
                    # Bust 2s snapshot cache by waiting or calling build_global_snapshot + HTTP check
                    snap_acc, _ = build_global_snapshot()
                    t_acc = find_task(snap_acc, "ui-bl")
                    bl_acc = t_acc["plan"]["baseline"]
                    assert bl_acc["status"] == "passed_with_accepted_failures", bl_acc
                    assert bl_acc["blocks_approval"] is False, bl_acc
                    assert t_acc["plan"]["ready_for_approval"] is True, t_acc["plan"]
                    assert isinstance(t_acc["plan"]["review_revision"], str) and len(t_acc["plan"]["review_revision"]) >= 8, t_acc["plan"]
                    acc_step = next(s for s in bl_acc["steps"] if s["id"] == check_step["id"])
                    assert acc_step["status"] == "failed", "accepted failure must never mutate step status to passed"
                    assert acc_step["accepted"] is True, acc_step
                    assert len(bl_acc["accepted_failures"]) == 1, bl_acc["accepted_failures"]
                    assert bl_acc["accepted_failures"][0]["by"] == "Alice"

                    # 4. Mutate lockfile -> stale state blocks approval without subprocess probes
                    (tref.worktree / "requirements.txt").write_text("pytest==8.1.0\n", encoding="utf-8")
                    with mock.patch.object(
                        wf_baseline,
                        "_probe_tool_version",
                        side_effect=AssertionError("Stale lockfile check in snapshot must not spawn subprocesses"),
                    ):
                        snap_stale, _ = build_global_snapshot()
                    t_stale = find_task(snap_stale, "ui-bl")
                    bl_stale = t_stale["plan"]["baseline"]
                    assert bl_stale["status"] == "stale", bl_stale
                    assert bl_stale["blocks_approval"] is True, bl_stale
                    assert t_stale["plan"]["review_revision"] is None, t_stale["plan"]
                    assert len(bl_stale["stale_accepted_failures"]) == 1, bl_stale

                    # Restore lockfile to clean base and record all steps passing -> passed state
                    (tref.worktree / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
                    run_cli(
                        [
                            "plan", "baseline", "record", "ui-bl",
                            "--project", "personal/demo",
                            "--step", check_step["id"],
                            "--status", "passed",
                            "--exit-code", "0",
                            "--log-text", "ALL CHECKS PASSED\n",
                        ],
                        cwd=repo,
                        state_dir=state_dir,
                        check=True,
                    )
                    snap_pass, _ = build_global_snapshot()
                    t_pass = find_task(snap_pass, "ui-bl")
                    bl_pass = t_pass["plan"]["baseline"]
                    assert bl_pass["status"] == "passed", bl_pass
                    assert bl_pass["blocks_approval"] is False, bl_pass
                    assert bl_pass["accepted_failures"] == [], bl_pass
                    assert bl_pass["stale_accepted_failures"] == [], bl_pass
                    assert t_pass["plan"]["ready_for_approval"] is True, t_pass["plan"]
                    assert isinstance(t_pass["plan"]["review_revision"], str) and len(t_pass["plan"]["review_revision"]) >= 8

                    # 5. Verify dashboard.html renders English Baseline Preflight card & valid JS syntax
                    with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
                        assert resp.status == 200
                        html = resp.read().decode("utf-8")
                    assert "Baseline Preflight" in html, "Baseline Preflight card missing from dashboard.html"
                    assert "Accepted Known Failures" in html, "Accepted Known Failures section missing from dashboard.html"
                    assert "runweld plan baseline run " in html, "copyable baseline run command missing"
                    assert "runweld plan baseline accept " in html, "copyable baseline accept command missing"
                    assert "blocks_approval" in html, "planApprovalCommand / UI must guard on baseline.blocks_approval"
                    assert "baselineLogFile" in html, "baseline log drawer helper missing"
                    # D9: Uncompiled draft check must precede baseline.blocks_approval in planReadinessInfo
                    draft_idx = html.index("if (p.readiness === 'draft')")
                    bl_block_idx = html.index("if (p.baseline?.blocks_approval)")
                    assert draft_idx < bl_block_idx, "planReadinessInfo must check p.readiness === 'draft' before baseline.blocks_approval"

                    # Extract inline <script> blocks and validate JS syntax with node --check
                    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.DOTALL)
                    inline_scripts = [s for s in scripts if s.strip()]
                    assert inline_scripts, "expected inline scripts in dashboard.html"
                    for idx, body in enumerate(inline_scripts):
                        js_path = root / f"dashboard-script-{idx}.js"
                        js_path.write_text(body, encoding="utf-8")
                        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
                        assert proc.returncode == 0, f"JS syntax error in script #{idx}:\n{proc.stderr}"
                finally:
                    server.shutdown()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
