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

from v9_helpers import git_run, make_repo, run_cli

from runweld.factory.config import read_project_file, write_local_secrets, write_project_file
from runweld.factory.detect import ensure_agents_symlink
from runweld.ui import api as ui_api
from runweld.ui.api import (
    api_get_factory_config,
    api_get_project_config,
    api_get_project_env,
    api_get_project_knowledge,
    api_get_tools,
    resolve_project_by_key,
    resolve_task_by_key,
)
from runweld.ui.server import DASHBOARD_HTML_PATH, create_ui_server
from runweld.ui.snapshot import build_global_snapshot


def http_request(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, data: bytes | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def header_ci(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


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

    # 0. All mutating UI API functions & AsyncOrchestratorRuntime are removed in Stage 2
    for removed_symbol in (
        "AsyncOrchestratorRuntime",
        "api_put_factory_config",
        "api_put_project_config",
        "api_put_project_env",
        "api_put_project_knowledge",
        "api_put_factories_root",
        "api_init_factory",
        "api_clone_factory",
        "api_add_factory",
        "api_onboard_project",
        "api_link_project",
        "api_pick_directory",
        "api_create_task",
        "api_send_chat",
        "api_run_task",
        "api_stop_task",
        "api_task_action",
        "api_test_tool",
        "api_get_runner_models",
    ):
        assert not hasattr(ui_api, removed_symbol), f"mutating UI symbol must be removed: {removed_symbol}"

    # 1. Read-only tools probe (no runtime argument)
    tools = api_get_tools()
    assert isinstance(tools["tools"], list) and tools["tools"]
    assert [r["name"] for r in tools["runners"]] == ["agy", "codex", "opencode"]
    assert isinstance(tools["herdr"], dict)
    assert tools["health"]["checked_at"]
    assert tools["health"]["git"]["available"] is True
    assert "herdr" in tools["health"]
    assert tools["health"]["api"]["connected"] is True
    assert tools["health"]["api"]["read_only"] is True

    # 2. Configure factory & project via CLI, write_project_file, write_local_secrets, and knowledge files
    factory_dir = tmp / "factory"
    repo = make_repo(tmp, "app")
    (repo / "AGENTS.md").write_text("# Rules\nAlways test.\n", encoding="utf-8")
    git_run(["add", "AGENTS.md"], cwd=repo)
    git_run(["commit", "-m", "docs: add AGENTS.md"], cwd=repo)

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
            "--build", "npm run build",
        ],
        cwd=repo, state_dir=sdir, check=True,
    )

    pref = resolve_project_by_key("work/app")
    assert pref.key == "work/app"

    raw_pcfg = read_project_file(pref, required=True)
    assert raw_pcfg is not None
    raw_pcfg["executors"] = {
        **(raw_pcfg.get("executors") or {}),
        "implementer": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
    }
    raw_pcfg["checks"] = {**(raw_pcfg.get("checks") or {}), "build": "npm run build"}
    raw_pcfg["runtime"] = {**(raw_pcfg.get("runtime") or {}), "env_files": [".env"], "workspace": "worktree"}
    write_project_file(pref, raw_pcfg)

    sec_path = write_local_secrets(
        pref,
        env={"API_TOKEN": "SUPER_SECRET_VALUE_999"},
        accounts={"qa": "qa@test / secret123"},
        notes={"staging": "internal-note-777"},
    )
    assert stat.S_IMODE(sec_path.stat().st_mode) == 0o600

    assert ensure_agents_symlink(pref, force=True) is True
    pref.knowledge_path.write_text("# Knowledge\nDomain architecture notes.\n", encoding="utf-8")
    pref.lessons_path.write_text("# Lessons\n- Be fast\n", encoding="utf-8")

    # 3. Read-only factory & project config APIs (including checks.build)
    f0 = api_get_factory_config("work")
    assert f0["name"] == "work" and f0["path"]
    assert f0["config"]["executors"]["primary"]["provider"] == "agy"

    p0 = api_get_project_config("work/app")
    assert p0["project"] == "work/app" and p0["path"] and p0["config_path"]
    assert p0["raw"]["checks"]["build"] == "npm run build"
    assert p0["effective"]["checks"]["build"] == "npm run build"
    assert p0["effective"]["runtime"]["env_files"] == [".env"]
    assert p0["effective"]["executors"]["implementer"]["provider"] == "codex"
    assert p0["raw"]["executors"]["implementer"]["model"] == "gpt-5.4"

    # 4. Read-only project env API MUST strictly redact secret values
    env_read = api_get_project_env("work/app")
    assert env_read["project"] == "work/app"
    assert env_read["exists"] is True
    assert env_read["redacted"] is True
    assert "API_TOKEN" in env_read["env_keys"]
    assert any(entry["key"] == "API_TOKEN" and entry["configured"] is True for entry in env_read["env_entries"])
    assert "qa" in env_read["account_keys"]
    assert "staging" in env_read["note_keys"]
    env_json = json.dumps(env_read)
    assert "SUPER_SECRET_VALUE_999" not in env_json, "secret env value leaked in api_get_project_env"
    assert "secret123" not in env_json, "secret account value leaked in api_get_project_env"
    assert "internal-note-777" not in env_json, "secret note value leaked in api_get_project_env"

    # 5. Read-only project knowledge API exposes AGENTS symlink, knowledge.md, lessons.md (never secrets)
    kn = api_get_project_knowledge("work/app")
    assert kn["project"] == "work/app"
    assert kn["agents_symlink"] is True
    assert kn["agents_target"] and kn["agents_target"].endswith("AGENTS.md")
    assert "Always test." in (kn["agents_md"] or "")
    assert "Domain architecture notes." in (kn["knowledge_md"] or "")
    assert "Be fast" in (kn["lessons_md"] or "")
    assert "API_TOKEN" in kn["local_secret_env_keys"]
    assert "qa" in kn["local_secret_account_keys"]
    kn_json = json.dumps(kn)
    assert "SUPER_SECRET_VALUE_999" not in kn_json and "secret123" not in kn_json

    # 6. Create task via CLI and verify snapshot exposes read_only + plan.review_revision + unconfigured factory
    created = json.loads(
        run_cli(
            ["task", "start", "ui-demo", "--goal", "Ship Observatory UI", "--workspace", "worktree", "--json"],
            cwd=repo, state_dir=sdir, check=True,
        ).stdout
    )
    tree_u = Path(created["worktree"])
    tdir_u = Path(created["task_dir"])
    run_cli(["clarify", "skip", "--by", "Oleg", "--words", "clear", "--reason", "clear"], cwd=tree_u, state_dir=sdir, check=True)
    run_cli(["prototype", "skip", "--by", "Oleg", "--words", "none", "--reason", "none"], cwd=tree_u, state_dir=sdir, check=True)
    run_cli(["spec", "approve", "--none", "--reason", "ui test", "--by", "Oleg", "--words", "ok"], cwd=tree_u, state_dir=sdir, check=True)
    run_cli(["plan", "start"], cwd=tree_u, state_dir=sdir, check=True)
    (tdir_u / "plan.md").write_text(
        "# UI Demo\n\nGate: small\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Works — you check\n",
        encoding="utf-8",
    )
    (tdir_u / "summary.md").write_text("Single phase.\n", encoding="utf-8")
    run_cli(["plan", "compile"], cwd=tree_u, state_dir=sdir, check=True)

    tref_resolved = resolve_task_by_key("work/app", "ui-demo")
    assert tref_resolved.task_id == "ui-demo" and tref_resolved.project.key == "work/app"

    run_cli(["factory", "init", "bare", str(tmp / "bare-factory")], cwd=tmp, state_dir=sdir, check=True)
    repo2 = make_repo(tmp, "app2")
    run_cli(
        [
            "project", "onboard", "--factory", "bare",
            "--primary-provider", "codex", "--primary-model", "gpt-5.4", "--primary-effort", "high",
            "--secondary-provider", "codex", "--secondary-model", "gpt-5.4-mini", "--secondary-effort", "medium",
        ],
        cwd=repo2, state_dir=sdir, check=True,
    )
    p2_cfg = api_get_project_config("bare/app2")
    assert p2_cfg["raw"]["executors"]["primary"]["model"] == "gpt-5.4"
    assert p2_cfg["raw"]["executors"]["secondary"]["model"] == "gpt-5.4-mini"

    snap, _etag = build_global_snapshot()
    assert snap.get("read_only") is True
    work_fac = next(f for f in snap["factories"] if f["name"] == "work")
    assert work_fac["executors_configured"] is True
    assert work_fac["executors"]["primary"]["provider"] == "agy"
    assert work_fac["executors"]["secondary"]["provider"] == "opencode"
    bare_fac = next(f for f in snap["factories"] if f["name"] == "bare")
    assert bare_fac["executors_configured"] is False
    ui_task = next(t for p in snap["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
    assert ui_task["plan"]["review_revision"], f"expected snapshot plan.review_revision, got {ui_task['plan']}"

    # 7. Shipped dashboard HTML is strictly English, read-only, no CSRF, no SSE
    assert DASHBOARD_HTML_PATH.is_file(), f"missing dashboard at {DASHBOARD_HTML_PATH}"
    dash_text = DASHBOARD_HTML_PATH.read_text(encoding="utf-8")
    assert 'lang="en"' in dash_text
    assert "runweld-csrf" not in dash_text
    assert "/api/events" not in dash_text
    assert "EventSource" not in dash_text
    assert not re.search(r"[\u0400-\u04ff]", dash_text), "shipped UI must remain strictly English"

    # 8. Live strictly read-only HTTP server checks (skipped cleanly only if OS sandbox forbids loopback bind)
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
        # GET / serves dashboard with NO CSRF meta tag and NO /api/events
        st, _h, body = http_request(f"{base}/", method="GET")
        assert st == 200
        html = body.decode("utf-8")
        assert "runweld-csrf" not in html, "read-only observatory HTML must NOT inject runweld-csrf"
        assert "/api/events" not in html, "read-only observatory HTML must NOT reference /api/events"
        assert "EventSource" not in html, "read-only observatory HTML must NOT use EventSource"

        # GET /api/state -> 200, read_only=True, plan.review_revision, ETag -> 304 on If-None-Match
        st_s, hdrs_s, body_s = http_request(f"{base}/api/state", method="GET")
        assert st_s == 200
        etag = header_ci(hdrs_s, "ETag")
        assert etag, f"expected ETag header on /api/state, got {hdrs_s}"
        state_payload = json.loads(body_s.decode("utf-8"))
        assert state_payload.get("read_only") is True
        assert "running_tasks" in state_payload and "active_sessions" in state_payload
        http_task = next(tk for p in state_payload["projects"] for tk in p["tasks"] if tk["id"] == "ui-demo")
        assert http_task["plan"]["review_revision"]

        st_304, _h304, body_304 = http_request(f"{base}/api/state", method="GET", headers={"If-None-Match": etag})
        assert st_304 == 304 and body_304 == b""

        # HEAD /api/state -> 200 with empty body
        st_head, hdrs_head, body_head = http_request(f"{base}/api/state", method="HEAD")
        assert st_head == 200 and body_head == b"", f"expected HEAD 200 with empty body, got {st_head} / {len(body_head)}B"
        assert header_ci(hdrs_head, "ETag")

        # GET /api/project/env?project=work/app -> redacted, zero secret values
        st_env, _henv, body_env = http_request(f"{base}/api/project/env?project=work/app", method="GET")
        assert st_env == 200
        raw_env_text = body_env.decode("utf-8")
        assert "SUPER_SECRET_VALUE_999" not in raw_env_text
        assert "secret123" not in raw_env_text
        assert "internal-note-777" not in raw_env_text
        http_env = json.loads(raw_env_text)
        assert http_env["redacted"] is True
        assert "API_TOKEN" in http_env["env_keys"]
        assert "qa" in http_env["account_keys"]

        # GET /api/project/knowledge?project=work/app -> knowledge + AGENTS symlink, zero secret values
        st_kn, _hkn, body_kn = http_request(f"{base}/api/project/knowledge?project=work/app", method="GET")
        assert st_kn == 200
        raw_kn_text = body_kn.decode("utf-8")
        assert "SUPER_SECRET_VALUE_999" not in raw_kn_text and "secret123" not in raw_kn_text
        http_kn = json.loads(raw_kn_text)
        assert http_kn["agents_symlink"] is True
        assert http_kn["agents_target"] and http_kn["agents_target"].endswith("AGENTS.md")
        assert "Always test." in (http_kn["agents_md"] or "")
        assert "Domain architecture notes." in (http_kn["knowledge_md"] or "")
        assert "Be fast" in (http_kn["lessons_md"] or "")

        # GET /api/tools -> 200 with read_only health flag
        st_tl, _htl, body_tl = http_request(f"{base}/api/tools", method="GET")
        assert st_tl == 200
        http_tools = json.loads(body_tl.decode("utf-8"))
        assert http_tools["health"]["api"]["read_only"] is True

        # GET /api/events (removed SSE endpoint) -> 404
        st_ev, _hev, _bev = http_request(f"{base}/api/events", method="GET")
        assert st_ev == 404, f"expected 404 on removed /api/events, got {st_ev}"

        # ALL mutating HTTP methods (POST, PUT, DELETE, PATCH) on ANY path -> 405 with Allow: GET, HEAD
        mutating_paths = (
            "/api/state",
            "/api/tasks",
            "/api/tasks/chat",
            "/api/tasks/action",
            "/api/factory/config",
            "/api/project/config",
            "/api/project/env",
            "/api/project/knowledge",
            "/api/settings/factories-root",
        )
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            payload = b"{}" if method != "DELETE" else None
            for path in mutating_paths:
                code, hdrs_m, _bm = http_request(
                    f"{base}{path}",
                    method=method,
                    headers={"Content-Type": "application/json"} if payload else {},
                    data=payload,
                )
                allow = header_ci(hdrs_m, "Allow")
                assert code == 405, f"expected 405 for {method} {path}, got {code}"
                assert allow == "GET, HEAD", f"expected Allow: GET, HEAD for {method} {path}, got {allow!r}"

        # Non-loopback Host header -> 403 on BOTH GET and POST
        st_bad_get, _hbg, _bbg = http_request(f"{base}/api/state", method="GET", headers={"Host": "evil.example.com"})
        assert st_bad_get == 403, f"expected 403 for bad Host on GET, got {st_bad_get}"
        st_bad_post, _hbp, _bbp = http_request(
            f"{base}/api/tasks",
            method="POST",
            headers={"Host": "evil.example.com", "Content-Type": "application/json"},
            data=b"{}",
        )
        assert st_bad_post == 403, f"expected 403 for bad Host on POST, got {st_bad_post}"
    finally:
        server.shutdown()
        server.server_close()

print("ok")
PY
