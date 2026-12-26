"""Stage 3 read-only UI API, global snapshot, dashboard HTML, and loopback HTTP server tests."""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from runweld.factory.config import read_project_file, write_local_secrets, write_project_file
from runweld.factory.detect import ensure_agents_symlink
from runweld.state import db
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
from cli_helpers import complete_clarify, git_run, make_repo, run_cli, satisfy_baseline, write_run_contract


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


class TestStage3UiApi(unittest.TestCase):
    def test_stage3_ui_api_and_server(self) -> None:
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
            assert [r["name"] for r in tools["runners"]] == ["agy", "claude", "codex", "opencode"]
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
            (repo / "scripts" / "check").write_text("#!/usr/bin/env bash\nruff check\n", encoding="utf-8")
            git_run(["add", "AGENTS.md", "scripts/check"], cwd=repo)
            git_run(["commit", "-m", "Record repository check and rules"], cwd=repo)

            run_cli(["factory", "init", "work", str(factory_dir)], cwd=tmp, state_dir=sdir, check=True)
            run_cli(
                ["profile", "add", "fixture", "--factory", "work",
                 "--primary", "gemini-3.8-pro", "--primary-provider", "agy", "--primary-effort", "high",
                 "--secondary", "deepseek/v3", "--secondary-provider", "opencode"],
                cwd=tmp, state_dir=sdir, check=True,
            )
            run_cli(
                [
                    "project", "onboard", "--factory", "work", "--profile", "fixture",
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
            raw_pcfg["capabilities"] = {
                "browser": "Use the browser with an isolated test profile.",
                "database": "Seed the local test database.",
            }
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
            assert f0["config"]["profiles"]["fixture"]["secondary"]["provider"] == "opencode"
            assert f0["config"]["profiles"]["fixture"]["primary"]["provider"] == "agy"

            p0 = api_get_project_config("work/app")
            assert p0["project"] == "work/app" and p0["path"] and p0["config_path"]
            assert p0["raw"]["profile"] == "fixture"
            assert p0["effective"]["tiers"] == f0["config"]["profiles"]["fixture"]
            assert p0["raw"]["checks"]["build"] == "npm run build"
            assert p0["effective"]["checks"]["build"] == "npm run build"
            assert p0["effective"]["runtime"]["env_files"] == [".env"]
            assert p0["effective"]["executors"]["implementer"]["provider"] == "codex"
            assert p0["raw"]["executors"]["implementer"]["model"] == "gpt-5.4"
            audit = {row["command"]: row for row in p0.get("check_audit", [])}
            assert "scripts/check" in audit, "Project Settings must expose the actual check audit"
            assert audit["scripts/check"]["scope"] == "global", audit["scripts/check"]
            assert "scripts/check" in audit["scripts/check"]["source"], audit["scripts/check"]
            assert set(audit["scripts/check"]["selected"]) == {"phase", "full", "required"}
            project_rows = {(row["role"], row["scope"]): row for row in p0.get("assignments", [])}
            assert project_rows.get(("reviewer", "full"), {}).get("provider") == "agy", "project preview must show Reviewer Full"
            assert project_rows[("reviewer", "delta")]["provider"] == "opencode"
            assert project_rows[("implementer", None)]["override"] is True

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
            complete_clarify(result="Inspect the dashboard metadata and browser rendering.", cwd=tree_u, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "none", "--reason", "none"], cwd=tree_u, state_dir=sdir, check=True)
            run_cli(["plan", "start"], cwd=tree_u, state_dir=sdir, check=True)
            (tdir_u / "plan.md").write_text(
                "# UI Demo\n\n## Phases\n\n### Phase 1: Core\nBuild the core snapshot metadata and endpoints.\n- Keep it read-only.\nTerritory: src/app.py\nWaits: none\n\n### Phase 2: Polish\nTerritory: src/ui.py\nWaits: 1\n\nPolish the workspace layout.\n\n## Done\n\n1. Browser shows the project\n2. Layout appearance — you check\n",
                encoding="utf-8",
            )
            (tdir_u / "summary.md").write_text("Single phase.\n", encoding="utf-8")
            run_cli(["plan", "compile"], cwd=tree_u, state_dir=sdir, check=True)
            # Clean draft with empty [checks.phases] has zero contract_problems.
            clean_snap, _ = build_global_snapshot()
            clean_draft = next(t for p in clean_snap["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
            assert clean_draft["plan"].get("contract_problems", []) == [], clean_draft["plan"]
            assert clean_draft["plan"]["review_revision"] is None
            assert not any("approve" in action.get("command", "") for action in clean_draft["next_actions"])

            # Explicit bad check surfaces in contract_problems and blocks approval.
            run_path = tdir_u / "run.toml"
            original_run_text = run_path.read_text()
            write_run_contract(
                tdir_u,
                phase_checks={"1": ["echo passed"]},
            )
            incomplete, _ = build_global_snapshot()
            draft = next(t for p in incomplete["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
            assert draft["plan"]["review_revision"] is None
            problems = draft["plan"].get("contract_problems", [])
            assert any("does not verify anything" in p for p in problems), problems
            assert not any("approve" in action.get("command", "") for action in draft["next_actions"])
            run_path.write_text(original_run_text.replace(
                "[requirements]\n", '[requirements]\nbrowser = "Launch the app in an isolated browser profile."\n',
            ))
            bindings = {"1": ["ruff check src/app.py"], "2": ["ruff check src/ui.py"]}
            rationale = {"1": "Lint only the snapshot module."}
            write_run_contract(tdir_u, phase_checks=bindings, rationales=rationale)
            satisfy_baseline("ui-demo", cwd=tree_u, state_dir=sdir)

            # Seed scout fallback brief + symlinked scout brief (must be ignored)
            (tdir_u / "briefs").mkdir(parents=True, exist_ok=True)
            (tdir_u / "briefs" / "scout-auth.md").write_text("# Scout auth\n", encoding="utf-8")
            secret_file = tmp / "outside-secret.md"
            secret_file.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")
            (tdir_u / "briefs" / "scout-escape.md").symlink_to(secret_file)

            tref_resolved = resolve_task_by_key("work/app", "ui-demo")
            assert tref_resolved.task_id == "ui-demo" and tref_resolved.project.key == "work/app"

            # Verify fallback scouts, phase descriptions, checks, and zero `hc` spawns during build_global_snapshot()
            real_run = subprocess.run
            hc_calls = []

            def guard_no_hc(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and cmd:
                    exe = os.path.basename(str(cmd[0]))
                    if exe == "hc" or str(cmd[0]) == "hc":
                        hc_calls.append(cmd)
                return real_run(cmd, *args, **kwargs)

            with patch.object(subprocess, "run", side_effect=guard_no_hc), patch(
                "runweld.ui.api.audit_project_checks", side_effect=AssertionError("audit during global poll")
            ):
                snap_fallback, _etag_fb = build_global_snapshot()
            assert not hc_calls, f"build_global_snapshot must never spawn hc, saw: {hc_calls}"
            fb_task = next(t for p in snap_fallback["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
            assert fb_task["checks"] == {
                "build": "npm run build",
                "phase": ["scripts/check"],
                "full": ["scripts/check"],
                "required": ["scripts/check"],
                "phases": bindings,
                "rationale": rationale,
            }, fb_task["checks"]
            assert fb_task["project_requirements"]["capabilities"] == raw_pcfg["capabilities"]
            assert fb_task["project_requirements"]["required"] == ["scripts/check"]
            assert fb_task["requirements"] == {"browser": "Launch the app in an isolated browser profile."}
            assert "verification" not in fb_task, fb_task
            assert fb_task["plan"]["phases"][0]["description"] == "Build the core snapshot metadata and endpoints.\n- Keep it read-only.", fb_task["plan"]["phases"][0]
            assert fb_task["plan"]["phases"][1]["description"] == "Polish the workspace layout.", fb_task["plan"]["phases"][1]
            assert fb_task["scouts"] == [
                {"name": "auth", "status": "done", "duration_seconds": None, "started_at": None, "ended_at": None}
            ], fb_task["scouts"]
            assert fb_task["landed_commits"] == [], fb_task["landed_commits"]
            assert fb_task["live_workers"] == [], fb_task["live_workers"]

            # Seed scout attempt + running worker attempt (with ready.json, events.jsonl containing secret, plus symlinked worker)
            scout_att = db.insert_attempt(
                tref_resolved.pk,
                stage="clarify",
                subkey="scout-1-architecture",
                role="scout",
                provider="codex",
                model="gpt-5.4",
                effort="medium",
                status="running",
                started_at="2026-12-17T10:00:00Z",
            )
            db.finish_attempt(scout_att["id"], status="done", ended_at="2026-12-17T10:00:42Z")

            live_att = db.insert_attempt(
                tref_resolved.pk,
                stage="build",
                subkey="phase-1",
                role="implementer",
                provider="codex",
                model="gpt-5.4",
                effort="medium",
                status="running",
                started_at="2026-12-17T10:01:00Z",
            )
            wdir = tdir_u / "logs" / f"attempt-{live_att['id']}.worker"
            wdir.mkdir(parents=True, exist_ok=True)
            (wdir / "ready.json").write_text(
                json.dumps({"nonce": "secret-nonce", "address": "t9a8b7c", "pid": 12345, "token": "tok"}) + "\n",
                encoding="utf-8",
            )
            (wdir / "events.jsonl").write_text(
                json.dumps({"kind": "status", "text": "Booting worker"}) + "\n"
                + json.dumps({"kind": "tool", "text": "Running tests with SUPER_SECRET_VALUE_999 and qa@test / secret123"}) + "\n"
                + json.dumps({"kind": "usage", "data": {"input_tokens": 10}}) + "\n",
                encoding="utf-8",
            )

            sym_att = db.insert_attempt(
                tref_resolved.pk,
                stage="build",
                subkey="phase-2",
                role="implementer",
                provider="codex",
                model="gpt-5.4",
                effort="low",
                status="running",
                started_at="2026-12-17T10:02:00Z",
            )
            sym_wdir = tdir_u / "logs" / f"attempt-{sym_att['id']}.worker"
            sym_wdir.mkdir(parents=True, exist_ok=True)
            outside_ready = tmp / "outside-ready.json"
            outside_ready.write_text(json.dumps({"address": "tbad000"}) + "\n", encoding="utf-8")
            outside_events = tmp / "outside-events.jsonl"
            outside_events.write_text(json.dumps({"kind": "status", "text": "leaked outside"}) + "\n", encoding="utf-8")
            (sym_wdir / "ready.json").symlink_to(outside_ready)
            (sym_wdir / "events.jsonl").symlink_to(outside_events)

            run_cli(["factory", "init", "bare", str(tmp / "bare-factory")], cwd=tmp, state_dir=sdir, check=True)
            repo2 = make_repo(tmp, "app2")
            run_cli(
                [
                    "project", "onboard", "--factory", "bare",
                    "--planner-provider", "codex", "--planner-model", "gpt-5.4", "--planner-effort", "high",
                ],
                cwd=repo2, state_dir=sdir, check=True,
            )
            p2_cfg = api_get_project_config("bare/app2")
            assert "tiers" not in p2_cfg["effective"]
            assert p2_cfg["raw"]["executors"]["planner"]["model"] == "gpt-5.4"

            snap, _etag = build_global_snapshot()
            assert snap.get("read_only") is True
            work_fac = next(f for f in snap["factories"] if f["name"] == "work")
            assert work_fac["executors_configured"] is True
            assert work_fac["profiles"]["fixture"]["secondary"]["provider"] == "opencode"
            assert work_fac["profiles"]["fixture"]["primary"]["provider"] == "agy"
            bare_fac = next(f for f in snap["factories"] if f["name"] == "bare")
            assert bare_fac["executors_configured"] is False
            ui_task = next(t for p in snap["projects"] for t in p["tasks"] if t["id"] == "ui-demo")
            base_stages = ["clarify", "prototype", "plan", "build", "review", "judge", "human-gate", "finish"]
            assert snap["stages"] == base_stages, snap["stages"]
            assert ui_task["stage"] == "plan", ui_task["stage"]
            assert ui_task["display_stage"] == "plan", ui_task["display_stage"]
            assert ui_task["active_round"] is None, ui_task["active_round"]
            assert ui_task["display_stages"] == base_stages, ui_task["display_stages"]
            assert ui_task["plan"]["review_revision"], f"expected snapshot plan.review_revision, got {ui_task['plan']}"
            pending = json.loads(run_cli(
                ["task", "start", "pending", "--goal", "Select executors", "--json"],
                cwd=repo2, state_dir=sdir, check=True,
            ).stdout)
            write_project_file(pref, {key: val for key, val in raw_pcfg.items() if key != "profile"})
            try:
                offered = json.loads(run_cli(
                    ["task", "start", "offered", "--goal", "Choose from the factory catalog", "--json"],
                    cwd=repo, state_dir=sdir, check=True,
                ).stdout)
            finally:
                write_project_file(pref, raw_pcfg)
            pending_snap, _ = build_global_snapshot()
            pending_tasks = {t["id"]: t for p in pending_snap["projects"] for t in p["tasks"]}
            pending_task = pending_tasks[pending["id"]]
            assert pending_task.get("executor_selection", {}).get("state") == "pending", "unselected task should surface the selection hold"
            assert pending_task["executor_selection"]["options"] == []
            assert pending_task["checkpoint"] == "executor-selection"
            assert pending_task["plan"]["review_revision"] is None
            offered_task = pending_tasks[offered["id"]]
            option, = offered_task["executor_selection"]["options"]
            assert option["profile"] == "fixture" and option["provider"] is None
            assert option["tiers"] == f0["config"]["profiles"]["fixture"]
            assert option["assignments"] == p0["assignments"]
            command = shlex.split(option["command"])
            assert command[:-1] == ["runweld", "profile", "use", "fixture", "offered", "-p", "work/app", "--revision"], command
            assert re.fullmatch(r"[0-9a-f]{64}", command[-1]), command
            applied = json.loads(run_cli([*command[1:], "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
            assert applied["scope"] == "task" and applied["project"] == "work/app" and applied["task_id"] == offered["id"]
            assert applied["executor_selection"]["state"] == "selected" and applied["assignments"] == option["assignments"]
            assert ui_task["scouts"] == [
                {
                    "name": "architecture",
                    "status": "done",
                    "duration_seconds": 42.0,
                    "started_at": "2026-12-17T10:00:00Z",
                    "ended_at": "2026-12-17T10:00:42Z",
                }
            ], ui_task["scouts"]
            lw_by_subkey = {w["subkey"]: w for w in ui_task["live_workers"]}
            assert set(lw_by_subkey) == {"phase-1", "phase-2"}, ui_task["live_workers"]
            assert lw_by_subkey["phase-1"] == {
                "attempt_id": live_att["id"],
                "stage": "build",
                "subkey": "phase-1",
                "role": "implementer",
                "provider": "codex",
                "model": "gpt-5.4",
                "effort": "medium",
                "started_at": "2026-12-17T10:01:00Z",
                "terminal": "t9a8b7c",
                "msg": "Running tests with [redacted] and [redacted]",
            }, lw_by_subkey["phase-1"]
            assert lw_by_subkey["phase-2"]["terminal"] is None, lw_by_subkey["phase-2"]
            assert lw_by_subkey["phase-2"]["msg"] == "", lw_by_subkey["phase-2"]
            snap_json = json.dumps(snap)
            assert "SUPER_SECRET_VALUE_999" not in snap_json
            assert "secret123" not in snap_json
            assert "secret-nonce" not in snap_json
            assert "leaked outside" not in snap_json

            # 6b. Dynamic inline Round N snapshot fields across build / review / judge / human-gate
            run_cli(
                ["task", "start", "ui-rounds", "--goal", "Verify round snapshot fields", "--workspace", "worktree", "--json"],
                cwd=repo, state_dir=sdir, check=True,
            )
            rounds_tref = resolve_task_by_key("work/app", "ui-rounds")

            # Round 1 open in build
            with db.mutate_task_state(rounds_tref.pk) as r_state:
                r_state["stage"] = "build"
                r_state["rounds"] = [{"n": 1, "kind": "judge", "status": "in progress", "notes": []}]
                r_state["review"]["cycles"] = [{"id": 1, "round": None, "head": "abc1234", "findings": [], "checks": [], "results": [], "fixes": []}]
            snap_r1, _ = build_global_snapshot()
            assert snap_r1["stages"] == base_stages
            rt = next(t for p in snap_r1["projects"] for t in p["tasks"] if t["id"] == "ui-rounds")
            assert rt["stage"] == "build"
            assert rt["display_stage"] == "round-1"
            assert rt["active_round"] == 1
            assert rt["display_stages"] == ["clarify", "prototype", "plan", "build", "round-1", "review", "judge", "human-gate", "finish"]

            # Round 1 in review & judge (Cycle 2 linked to round 1)
            with db.mutate_task_state(rounds_tref.pk) as r_state:
                r_state["rounds"][0]["status"] = "done"
                r_state["review"]["cycles"].append({"id": 2, "round": 1, "head": "def5678", "findings": [], "checks": [], "results": [], "fixes": []})
            for st_name in ("review", "judge"):
                with db.mutate_task_state(rounds_tref.pk) as r_state:
                    r_state["stage"] = st_name
                snap_rc, _ = build_global_snapshot()
                rt = next(t for p in snap_rc["projects"] for t in p["tasks"] if t["id"] == "ui-rounds")
                assert rt["stage"] == st_name
                assert rt["display_stage"] == "round-1"
                assert rt["active_round"] == 1
                assert rt["display_stages"] == ["clarify", "prototype", "plan", "build", "round-1", "review", "judge", "human-gate", "finish"]

            # Round 2 active in build, then all rounds done at human-gate
            with db.mutate_task_state(rounds_tref.pk) as r_state:
                r_state["stage"] = "build"
                r_state["rounds"].append({"n": 2, "kind": "human", "status": "open", "notes": []})
            snap_r2, _ = build_global_snapshot()
            rt = next(t for p in snap_r2["projects"] for t in p["tasks"] if t["id"] == "ui-rounds")
            assert rt["stage"] == "build"
            assert rt["display_stage"] == "round-2"
            assert rt["active_round"] == 2
            assert rt["display_stages"] == ["clarify", "prototype", "plan", "build", "round-1", "round-2", "review", "judge", "human-gate", "finish"]

            with db.mutate_task_state(rounds_tref.pk) as r_state:
                r_state["rounds"][1]["status"] = "done"
                r_state["stage"] = "human-gate"
            snap_hg, _ = build_global_snapshot()
            rt = next(t for p in snap_hg["projects"] for t in p["tasks"] if t["id"] == "ui-rounds")
            assert rt["stage"] == "human-gate"
            assert rt["display_stage"] == "human-gate"
            assert rt["active_round"] is None
            assert rt["display_stages"] == ["clarify", "prototype", "plan", "build", "round-1", "round-2", "review", "judge", "human-gate", "finish"]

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
                    return
                raise

            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            t.start()
            reuse = patch("runweld.ui.server.SNAPSHOT_REUSE_SECONDS", 0)
            reuse.start()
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

                # Updating worker events.jsonl invalidates ETag and returns 200 with the updated live_workers msg
                with (wdir / "events.jsonl").open("a", encoding="utf-8") as ef:
                    ef.write(json.dumps({"kind": "status", "text": "Phase 1 checks passing"}) + "\n")
                st_200_ev, hdrs_ev, body_ev = http_request(f"{base}/api/state", method="GET", headers={"If-None-Match": etag})
                assert st_200_ev == 200, f"expected 200 after events.jsonl update, got {st_200_ev}"
                etag_ev = header_ci(hdrs_ev, "ETag")
                assert etag_ev and etag_ev != etag
                ev_task = next(tk for p in json.loads(body_ev.decode("utf-8"))["projects"] for tk in p["tasks"] if tk["id"] == "ui-demo")
                ev_w1 = next(w for w in ev_task["live_workers"] if w["subkey"] == "phase-1")
                assert ev_w1["msg"] == "Phase 1 checks passing", ev_w1

                # D1: Secret straddling the 140-char boundary must be redacted BEFORE truncation
                straddling_text = ("x" * 125) + " SUPER_SECRET_VALUE_999 tail"
                with (wdir / "events.jsonl").open("a", encoding="utf-8") as ef:
                    ef.write(json.dumps({"kind": "tool", "text": straddling_text}) + "\n")
                st_200_d1, _hdrs_d1, body_d1 = http_request(f"{base}/api/state", method="GET", headers={"If-None-Match": etag_ev})
                assert st_200_d1 == 200, f"expected 200 after boundary secret event, got {st_200_d1}"
                d1_task = next(tk for p in json.loads(body_d1.decode("utf-8"))["projects"] for tk in p["tasks"] if tk["id"] == "ui-demo")
                d1_w1 = next(w for w in d1_task["live_workers"] if w["subkey"] == "phase-1")
                assert "SUPER_SECRET" not in d1_w1["msg"], f"D1: secret prefix leaked across 140-char boundary: {d1_w1['msg']!r}"
                assert "[redacted]" in d1_w1["msg"], f"D1: expected [redacted] in msg: {d1_w1['msg']!r}"
                assert len(d1_w1["msg"]) <= 140, f"D1: msg exceeded 140 chars: {len(d1_w1['msg'])}"

                # [run#tier-preview] Dashboard assignments agree with the CLI and preserve approved settings after drift
                tiered = json.loads(run_cli(
                    [
                        "task", "start", "ui-tiers", "--goal", "Inspect model choices",
                        "--primary", "gpt-6.3-astra", "--primary-provider", "codex", "--primary-effort", "high",
                        "--secondary", "gpt-6.2-sol", "--secondary-provider", "codex", "--secondary-effort", "high",
                        "--reviewer-model", "gpt-6.2-sol", "--json",
                    ],
                    cwd=repo, state_dir=sdir, check=True,
                ).stdout)
                tier_tree = Path(tiered["worktree"])
                tier_dir = Path(tiered["task_dir"])

                def tier_cli(*args):
                    return json.loads(run_cli(list(args) + ["--json"], cwd=tier_tree, state_dir=sdir, check=True).stdout)

                def tier_snapshot():
                    code, _, body = http_request(f"{base}/api/state")
                    assert code == 200
                    return next(t for p in json.loads(body)["projects"] for t in p["tasks"] if t["id"] == "ui-tiers")

                complete_clarify(result="Inspect draft and approved executor routing.", cwd=tier_tree, state_dir=sdir)
                run_cli(["prototype", "skip", "--by", "Test", "--words", "skip", "--reason", "fixture"],
                        cwd=tier_tree, state_dir=sdir, check=True)
                tier_cli("plan", "start")
                for name in ("plan.md", "summary.md"):
                    (tier_dir / name).write_bytes((tdir_u / name).read_bytes())
                tier_run = tier_dir / "run.toml"
                tier_run.write_text(tier_run.read_text().replace(
                    "[requirements]\n", '[requirements]\nbrowser = "Launch the app in an isolated browser profile."\n',
                ))
                write_run_contract(tier_dir, phase_checks=bindings, rationales=rationale)
                tier_cli("plan", "compile")
                satisfy_baseline("ui-tiers", cwd=tier_tree, state_dir=sdir)
                preview = tier_cli("plan", "review")
                draft = tier_snapshot()
                routed = tier_cli("next")
                assert "default" not in routed["executors"], routed["executors"]
                assert routed["executors"]["planner"] == "codex / gpt-6.3-astra / high"
                assert routed["executors"]["scout"] == "codex / gpt-6.2-sol / high"
                assert routed["executors"]["implementer"] == "codex / gpt-5.4 / medium"
                ask = next(action for action in routed["actions"] if action.get("checkpoint") == "plan-approval")
                assert draft["checkpoint"] == "plan-approval" and draft["human_prompt"] == ask["summary"]
                output = run_cli(["next"], cwd=tier_tree, state_dir=sdir, check=True).stdout
                assert "default=" not in output and "Implementer [Secondary] — gpt-5.4 (medium) · override · codex" in output
                assert draft["run_source"] == "draft" and draft["run_drifted"] is False
                assert draft["assignments"] == preview["assignments"] == tier_cli("task", "executors")["assignments"]
                assert draft.get("executor_selection") == preview["executor_selection"] == routed["executor_selection"]
                for section in ("checks", "runtime"):
                    assert draft[section] == preview[section]
                assert draft["finish_settings"] == preview["finish"]
                assert "SUPER_SECRET_VALUE_999" not in json.dumps(draft)
                assert len(draft["roles"]) == 9
                assert len(draft["assignments"]) == 10
                assert [
                    (row["scope"], row["tier"], row["model"], row["override"])
                    for row in draft["assignments"] if row["role"] == "reviewer"
                ] == [("full", "primary", "gpt-6.2-sol", True), ("delta", "secondary", "gpt-6.2-sol", True)]
                assert len(http_task["assignments"]) == 10
                assert http_task["roles"]["planner"]["model"] == "gemini-3.8-pro"

                original = tier_run.read_text()
                tier_run.write_text(original.replace(
                    '[executors.reviewer]\nmodel = "gpt-6.2-sol"',
                    '[executors.reviewer]\nmodel = "candidate-reviewer"',
                ))
                changed = tier_snapshot()
                assert changed["checkpoint"] == "executor-selection"
                assert changed["executor_selection"]["state"] == "changed"
                assert changed["executor_selection"]["changes"] == [{
                    "field": "executors.reviewer",
                    "before": {"model": "gpt-6.2-sol"},
                    "after": {"model": "candidate-reviewer"},
                }]
                assert changed["next_command"] == (
                    "runweld task config select ui-tiers -p work/app --revision " + changed["executor_selection"]["revision"]
                )
                tier_run.write_text(tier_run.read_text().replace(
                    'model = "gpt-6.3-astra"', 'model = "new-primary"',
                ).replace('model = "gpt-6.2-sol"', 'model = "new-secondary"', 1).replace(
                    '[runtime]\n', '[runtime]\ndev = "npm run dev"\ne2e = "npm run test:e2e"\n',
                ).replace('target = "main"', 'target = "integration"'))
                tier_cli("task", "config", "reset", "--role", "reviewer")
                preview = tier_cli("plan", "review")
                reset = tier_snapshot()
                assert reset["assignments"] == preview["assignments"]
                assert reset["executor_selection"] == preview["executor_selection"]
                assert reset["executor_selection"]["state"] == "changed"
                assert [change["field"] for change in reset["executor_selection"]["changes"]] == [
                    "tiers.primary", "tiers.secondary",
                ]
                assert reset["runtime"]["e2e"] == "npm run test:e2e"
                assert reset["runtime"]["env_files"] == [".env"]
                assert reset["finish_settings"]["target"] == "integration"
                assert [
                    (row["model"], row["override"]) for row in preview["assignments"] if row["role"] == "reviewer"
                ] == [("new-primary", False), ("new-secondary", False)]
                implementer = next(row for row in reset["assignments"] if row["role"] == "implementer")
                assert (implementer["model"], implementer["tier"], implementer["override"]) == ("gpt-5.4", "secondary", True)
                satisfy_baseline("ui-tiers", cwd=repo, state_dir=sdir)
                tier_cli("plan", "approve", "--revision", preview["revision"], "--by", "Test", "--words", "approved")
                approved = tier_snapshot()
                assert approved["run_source"] == "approved" and approved["run_drifted"] is False
                assert approved["assignments"] == preview["assignments"]
                assert approved["executor_selection"]["state"] == "selected"

                tier_run.write_text(tier_run.read_text().replace("new-secondary", "candidate-secondary"))
                assert tier_cli("plan", "review")["assignments"] != approved["assignments"]
                drifted = tier_snapshot()
                assert drifted["run_source"] == "approved" and drifted["run_drifted"] is True
                assert drifted["assignments"] == approved["assignments"] == tier_cli("task", "executors")["assignments"]
                assert drifted["runtime"] == approved["runtime"] and drifted["finish_settings"] == approved["finish_settings"]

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

                # 9. Scoped loopback Runweld Inbox UI endpoints + strict Origin/Host/Content-Type/method security
                mock_tok = "rw_ui_host_secret_tok_55443322"
                mock_code = "246810"
                mock_hits: list[tuple[str, str]] = []

                class _InboxStubHandler(http.server.BaseHTTPRequestHandler):
                    def log_message(self, format: str, *args):
                        return

                    def _send(self, code: int, obj: dict):
                        raw = json.dumps(obj).encode("utf-8")
                        self.send_response(code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)

                    def do_POST(self):
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                        mock_hits.append(("POST", self.path))
                        if self.path == "/v1/hosts/pair":
                            if body.get("code") != mock_code:
                                self._send(400, {"ok": False, "error": {"message": f"bad code {body.get('code')}"}})
                                return
                            self._send(200, {
                                "ok": True,
                                "data": {
                                    "host_id": "h_uimac",
                                    "label": body.get("label") or "UI Mac",
                                    "token": mock_tok,
                                    "factories": body.get("factories") or [],
                                },
                            })
                            return
                        if self.path == "/v1/hosts/disconnect":
                            self._send(200, {"ok": True, "data": {"disconnected": True}})
                            return
                        self._send(404, {"ok": False})

                    def do_GET(self):
                        mock_hits.append(("GET", self.path))
                        if self.path == "/v1/ingest/ping" and self.headers.get("Authorization") == f"Bearer {mock_tok}":
                            self._send(200, {"ok": True})
                            return
                        self._send(401, {"ok": False})

                    def do_PUT(self):
                        length = int(self.headers.get("Content-Length") or 0)
                        if length > 0:
                            self.rfile.read(length)
                        mock_hits.append(("PUT", self.path))
                        if self.headers.get("Authorization") == f"Bearer {mock_tok}":
                            self._send(200, {"ok": True})
                            return
                        self._send(401, {"ok": False})

                inbox_stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _InboxStubHandler)
                inbox_stub_url = f"http://127.0.0.1:{inbox_stub.server_address[1]}"
                threading.Thread(target=inbox_stub.serve_forever, daemon=True).start()
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                try:
                    # GET /api/inbox/status (disconnected)
                    st_is0, _his0, body_is0 = http_request(f"{base}/api/inbox/status", method="GET")
                    assert st_is0 == 200
                    is0 = json.loads(body_is0.decode("utf-8"))
                    assert is0["host"]["connected"] is False

                    # Security rejections on POST /api/inbox/*
                    st_no_orig, _h, _b = http_request(
                        f"{base}/api/inbox/test",
                        method="POST",
                        headers={"Content-Type": "application/json"},
                        data=b"{}",
                    )
                    assert st_no_orig == 403, f"expected 403 for missing Origin, got {st_no_orig}"

                    st_evil_orig, _h, _b = http_request(
                        f"{base}/api/inbox/test",
                        method="POST",
                        headers={"Content-Type": "application/json", "Origin": "http://evil.example.com"},
                        data=b"{}",
                    )
                    assert st_evil_orig == 403, f"expected 403 for foreign Origin, got {st_evil_orig}"

                    st_port_orig, _h, _b = http_request(
                        f"{base}/api/inbox/test",
                        method="POST",
                        headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:1"},
                        data=b"{}",
                    )
                    assert st_port_orig == 403, f"expected 403 for mismatched port Origin, got {st_port_orig}"

                    st_bad_host_inb, _h, _b = http_request(
                        f"{base}/api/inbox/test",
                        method="POST",
                        headers={"Host": "evil.example.com", "Origin": "http://evil.example.com", "Content-Type": "application/json"},
                        data=b"{}",
                    )
                    assert st_bad_host_inb == 403, f"expected 403 for non-loopback Host, got {st_bad_host_inb}"

                    st_bad_ct, _h, _b = http_request(
                        f"{base}/api/inbox/test",
                        method="POST",
                        headers={"Origin": base, "Content-Type": "text/plain"},
                        data=b"{}",
                    )
                    assert st_bad_ct == 415, f"expected 415 for non-JSON Content-Type, got {st_bad_ct}"

                    st_big, _h, _b = http_request(
                        f"{base}/api/inbox/connect",
                        method="POST",
                        headers={"Origin": base, "Content-Type": "application/json"},
                        data=b'{"x":"' + (b"a" * 17000) + b'"}',
                    )
                    assert st_big == 413, f"expected 413 for >16 KiB body, got {st_big}"

                    for bad_method in ("PUT", "PATCH", "DELETE"):
                        st_bm, _h, _b = http_request(
                            f"{base}/api/inbox/connect",
                            method=bad_method,
                            headers={"Origin": base, "Content-Type": "application/json"},
                            data=b"{}" if bad_method != "DELETE" else None,
                        )
                        assert st_bm == 405, f"expected 405 for {bad_method} /api/inbox/connect, got {st_bm}"

                    st_post_status, _h, _b = http_request(
                        f"{base}/api/inbox/status",
                        method="POST",
                        headers={"Origin": base, "Content-Type": "application/json"},
                        data=b"{}",
                    )
                    assert st_post_status == 405, f"expected 405 for POST /api/inbox/status, got {st_post_status}"

                    # Valid POST /api/inbox/connect with loopback Host + matching Origin
                    valid_hdrs = {"Origin": base, "Content-Type": "application/json"}
                    st_c, _hc, body_c = http_request(
                        f"{base}/api/inbox/connect",
                        method="POST",
                        headers=valid_hdrs,
                        data=json.dumps({"url": inbox_stub_url, "code": mock_code, "label": "UI Mac"}).encode("utf-8"),
                    )
                    assert st_c == 200, f"expected 200 on valid connect, got {st_c}: {body_c}"
                    text_c = body_c.decode("utf-8")
                    assert mock_tok not in text_c and mock_code not in text_c
                    data_c = json.loads(text_c)
                    assert data_c["connected"] is True and data_c["host_id"] == "h_uimac"

                    # GET /api/inbox/status (connected, zero token leak)
                    st_is1, _his1, body_is1 = http_request(f"{base}/api/inbox/status", method="GET")
                    assert st_is1 == 200
                    text_is1 = body_is1.decode("utf-8")
                    assert mock_tok not in text_is1 and mock_code not in text_is1
                    is1 = json.loads(text_is1)
                    assert is1["host"]["connected"] is True and is1["host"]["host_label"] == "UI Mac"

                    # Valid POST /api/inbox/test
                    st_t, _ht, body_t = http_request(f"{base}/api/inbox/test", method="POST", headers=valid_hdrs, data=b"{}")
                    assert st_t == 200
                    assert json.loads(body_t.decode("utf-8"))["ok"] is True

                    # Valid POST /api/inbox/sync
                    st_sy, _hsy, body_sy = http_request(f"{base}/api/inbox/sync", method="POST", headers=valid_hdrs, data=b"{}")
                    assert st_sy == 200
                    sy_data = json.loads(body_sy.decode("utf-8"))
                    assert sy_data["ok"] is True and sy_data["catalog_sync"]["synced"] is True
                    assert mock_tok not in body_sy.decode("utf-8")

                    # Valid POST /api/inbox/disconnect
                    st_dc, _hdc, body_dc = http_request(f"{base}/api/inbox/disconnect", method="POST", headers=valid_hdrs, data=b"{}")
                    assert st_dc == 200
                    dc_data = json.loads(body_dc.decode("utf-8"))
                    assert dc_data["disconnected"] is True and dc_data["remote_revoked"] is True
                    assert dc_data["host"]["connected"] is False
                finally:
                    os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
                    inbox_stub.shutdown()
                    inbox_stub.server_close()
            finally:
                reuse.stop()
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
