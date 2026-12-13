#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import urllib.error
import urllib.request

from v9_helpers import make_repo, run_cli

from runweld.errors import RunweldError
from runweld.state import db
from runweld.ui.snapshot import build_global_snapshot
from runweld.ui.api import (
    AsyncOrchestratorRuntime,
    api_create_task,
    api_get_factory_config,
    api_get_project_config,
    api_get_project_env,
    api_get_project_knowledge,
    api_get_tools,
    api_put_factory_config,
    api_put_project_config,
    api_put_project_env,
    api_put_project_knowledge,
    api_task_action,
)
from runweld.ui.server import DASHBOARD_HTML_PATH, create_ui_server

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    sdir = tmp / "state"
    os.environ["RUNWELD_STATE_DIR"] = str(sdir)
    os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
    os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"
    os.environ["GIT_AUTHOR_NAME"] = "Test"
    os.environ["GIT_AUTHOR_EMAIL"] = "test@example.com"
    os.environ["GIT_COMMITTER_NAME"] = "Test"
    os.environ["GIT_COMMITTER_EMAIL"] = "test@example.com"

    factory_dir = tmp / "factory"
    repo = make_repo(tmp, "app")
    run_cli(
        [
            "factory", "init", "work", str(factory_dir),
            "--primary-provider", "agy", "--primary-model", "gemini-3.8-pro", "--primary-effort", "high",
            "--secondary-provider", "opencode", "--secondary-model", "deepseek/v3",
        ],
        cwd=tmp, state_dir=sdir, check=True,
    )
    run_cli(
        [
            "project", "onboard", "--factory", "work",
            "--phase-check", "scripts/check",
            "--full-check", "scripts/check",
            "--required-check", "scripts/check",
        ],
        cwd=repo, state_dir=sdir, check=True,
    )

    runtime = AsyncOrchestratorRuntime()
    try:
        # 1. Tools probe returns built-in extensible runners
        tools = api_get_tools(runtime)
        assert [r["name"] for r in tools["runners"]] == ["agy", "codex", "opencode"]

        # 2. Factory config GET/PUT with per-role overrides
        f0 = api_get_factory_config("work")
        assert f0["config"]["executors"]["primary"]["provider"] == "agy"
        api_put_factory_config(
            {
                "name": "work",
                "executors": {
                    **f0["config"]["executors"],
                    "reviewer": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                },
            }
        )
        f1 = api_get_factory_config("work")
        assert f1["config"]["executors"]["reviewer"]["provider"] == "codex"

        # 3. Project config (including per-project role override), local 0600 env/accounts, and knowledge CRUD
        p0 = api_get_project_config("work/app")
        api_put_project_config(
            {
                "project": "work/app",
                "executors": {"implementer": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"}},
                "checks": p0["effective"]["checks"],
                "runtime": {**p0["effective"]["runtime"], "env_files": [".env"], "workspace": "worktree"},
                "finish": p0["effective"]["finish"],
            }
        )
        p1 = api_get_project_config("work/app")
        assert p1["effective"]["runtime"]["env_files"] == [".env"]
        assert p1["effective"]["executors"]["implementer"]["provider"] == "codex"
        assert p1["raw"]["executors"]["implementer"]["model"] == "gpt-5.4"

        env_res = api_put_project_env({"project": "work/app", "env": {"API_TOKEN": "tok-123"}, "accounts": {"qa": "qa@test"}})
        assert stat.S_IMODE(Path(env_res["path"]).stat().st_mode) == 0o600
        env_read = api_get_project_env("work/app")
        assert env_read["env"]["API_TOKEN"] == "tok-123" and env_read["accounts"]["qa"] == "qa@test"

        api_put_project_knowledge({"project": "work/app", "agents_md": "# Rules\nAlways test.\n", "lessons_md": "# Lessons\n- Be fast\n"})
        kn = api_get_project_knowledge("work/app")
        assert "Always test." in (kn["agents_md"] or "") and "Be fast" in (kn["lessons_md"] or "")

        # 4. Global task creation, stage actions, editable run.toml, notes & attempt log
        created = api_create_task(runtime, {"project": "work/app", "id": "ui-demo", "goal": "Ship Cockpit UI", "workspace": "worktree"})
        assert created["id"] == "ui-demo"
        api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "grill_skip", "reason": "clear"})
        api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "prototype_skip", "reason": "none"})
        api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "spec_approve", "none": True, "reason": "ui test"})

        pref = db.get_project_by_key("work", "app")
        tref, _st = db.get_task(pref.id, "ui-demo")
        tree_u = Path(created["worktree"])
        tdir_u = Path(created["task_dir"])
        run_cli(["plan", "start"], cwd=tree_u, state_dir=sdir, check=True)
        (tdir_u / "plan.md").write_text(
            "# UI Demo\n\nGate: small\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Works — you check\n",
            encoding="utf-8",
        )
        (tdir_u / "summary.md").write_text("Single phase.\n", encoding="utf-8")
        run_cli(["plan", "compile"], cwd=tree_u, state_dir=sdir, check=True)
        snap, _etag = build_global_snapshot()
        ui_task = next(t for p in snap["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
        rev_a = ui_task["plan"]["review_revision"]
        assert rev_a, f"expected snapshot plan.review_revision, got {ui_task['plan']}"

        # Missing or stale plan revision must be refused
        try:
            api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "plan_approve", "auto_run": False})
            raise AssertionError("expected missing-revision error")
        except RunweldError as exc:
            assert exc.code == "missing-revision"

        (tdir_u / "summary.md").write_text("Updated summary after user loaded page.\n", encoding="utf-8")
        try:
            api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "plan_approve", "revision": rev_a, "auto_run": False})
            raise AssertionError("expected stale revision refusal")
        except RunweldError as exc:
            assert "review-stale" in exc.message or exc.code == "cli-error"

        snap2, _etag2 = build_global_snapshot()
        ui_task2 = next(t for p in snap2["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
        rev_b = ui_task2["plan"]["review_revision"]
        assert rev_b and rev_b != rev_a
        api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "plan_approve", "revision": rev_b, "auto_run": False})

        api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "note_add", "text": "Check spacing", "cause": "feel-ui"})
        api_task_action(runtime, {"project": "work/app", "task": "ui-demo", "action": "task_cancel", "by": "Oleg", "reason": "done testing"})
    finally:
        runtime.close()

    # 5. Native dashboard exists and has zero Cyrillic
    assert DASHBOARD_HTML_PATH.is_file(), f"missing dashboard at {DASHBOARD_HTML_PATH}"
    dash_text = DASHBOARD_HTML_PATH.read_text(encoding="utf-8")
    assert "oklch(15% 0 0)" in dash_text and "Project settings" in dash_text and "Add repository" in dash_text
    assert not re.search(r"[\u0400-\u04ff]", dash_text), "shipped UI must remain strictly English"

    # 6. Live HTTP + CSRF + SSE check (skipped cleanly only if OS sandbox forbids loopback bind)
    try:
        server = create_ui_server(port=0)
    except Exception as exc:
        if "Operation not permitted" in str(exc):
            print("ok (unit API verified; loopback bind restricted by sandbox)")
            raise SystemExit(0)
        raise

    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            m = re.search(r'<meta name="runweld-csrf" content="([0-9a-f]+)">', html)
            assert m, "CSRF meta tag missing from served HTML"
            token = m.group(1)

        # POST without CSRF token -> 403
        req_no_csrf = urllib.request.Request(
            f"{base}/api/tasks",
            data=b'{}',
            method="POST",
            headers={"Origin": base, "Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req_no_csrf, timeout=5)
            raise AssertionError("expected 403 without CSRF token")
        except urllib.error.HTTPError as err:
            assert err.code == 403

        # POST /api/state -> 405
        req_405 = urllib.request.Request(f"{base}/api/state", data=b"{}", method="POST")
        try:
            urllib.request.urlopen(req_405, timeout=5)
            raise AssertionError("expected 405 on POST /api/state")
        except urllib.error.HTTPError as err:
            assert err.code == 405

        # Valid POST with Origin + CSRF token -> 200
        req_ok = urllib.request.Request(
            f"{base}/api/tasks",
            data=json.dumps({"project": "work/app", "id": "http-task", "goal": "Created via HTTP"}).encode("utf-8"),
            method="POST",
            headers={"Origin": base, "Content-Type": "application/json", "X-Runweld-Token": token},
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read())
            assert data["id"] == "http-task"

        # Business error (RunweldError) returns HTTP 400 JSON with recovery hint (not 500 AttributeError)
        req_bad = urllib.request.Request(
            f"{base}/api/tasks/action",
            data=json.dumps({"project": "work/app", "task": "http-task", "action": "plan_approve"}).encode("utf-8"),
            method="POST",
            headers={"Origin": base, "Content-Type": "application/json", "X-Runweld-Token": token},
        )
        try:
            urllib.request.urlopen(req_bad, timeout=5)
            raise AssertionError("expected 400 on missing plan revision")
        except urllib.error.HTTPError as err:
            assert err.code == 400
            err_body = json.loads(err.read().decode("utf-8"))
            assert err_body["error"] == "missing-revision" and err_body.get("recovery")

        # SSE /api/events sends connected event
        with urllib.request.urlopen(f"{base}/api/events", timeout=5) as resp:
            line1 = resp.readline().decode("utf-8")
            assert "event: connected" in line1
    finally:
        server.shutdown()
        server.server_close()

print("ok")
PY
