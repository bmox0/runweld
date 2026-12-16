#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
from pathlib import Path
import json
import os
import stat
import tempfile

from v9_helpers import git_run, make_repo, run_cli

from runweld.factory.config import (
    load_effective_project_config,
    read_local_secrets,
    write_local_secrets,
    write_project_file,
)
from runweld.prompts import list_prompt_templates, render_prompt
from runweld.state import db
from runweld.state.schema import resolve_role_executor, validate_env_files, validate_executors
from runweld.ui.snapshot import build_global_snapshot

# 1. Prompt templates exist and render cleanly
templates = list_prompt_templates()
for expected in (
    "implementer-phase.md",
    "implementer-fix.md",
    "implementer-round.md",
    "reviewer.md",
    "verifier.md",
    "judge.md",
    "planner.md",
    "manager.md",
    "lander.md",
    "reporter.md",
    "handoff.md",
):
    assert expected in templates, f"missing template {expected}"

rendered = render_prompt("planner", task_id="demo", project="work/app", goal="Ship it", stage="clarify")
assert "demo" in rendered and "Ship it" in rendered and "{{task_id}}" not in rendered

# 2. Named role executor resolution & fallback
cfg = {
    "executors": {
        "primary": {"provider": "agy", "model": "gemini-3.8-pro", "effort": "high"},
        "secondary": {"provider": "opencode", "model": "deepseek-v3"},
        "reviewer": {"provider": "codex", "model": "gpt-5.4", "effort": "xhigh"},
        "verifier": {"provider": "agy"},  # switches provider without model -> must NOT inherit deepseek-v3
    }
}
assert validate_executors(cfg["executors"]) == []
assert resolve_role_executor(cfg, "planner")["model"] == "gemini-3.8-pro"
assert resolve_role_executor(cfg, "implementer")["model"] == "deepseek-v3"
assert resolve_role_executor(cfg, "reviewer", cycle_id=1)["provider"] == "codex"
assert resolve_role_executor(cfg, "reviewer", cycle_id=2)["provider"] == "codex"
assert resolve_role_executor(cfg, "verifier") == {"provider": "agy"}
assert resolve_role_executor(cfg, "judge")["provider"] == "agy"

# 3. env_files validation rejects escapes
assert validate_env_files([".env", "apps/web/.env.local", ".env"]) == [".env", "apps/web/.env.local"]
try:
    validate_env_files(["../secret.env"])
    raise AssertionError("expected bad-env-files")
except Exception as exc:
    assert "bad-env-files" in str(getattr(exc, "code", exc))

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    sdir = tmp / "state"
    os.environ["RUNWELD_STATE_DIR"] = str(sdir)
    os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
    os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"
    factory_dir = tmp / "factory"
    repo = make_repo(tmp, "project")

    # Create an untracked .env file in repo (ignored via .gitignore)
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    git_run(["add", ".gitignore"], cwd=repo)
    git_run(["commit", "-m", "ignore env"], cwd=repo)
    (repo / ".env").write_text("API_URL=http://localhost:8080\n", encoding="utf-8")

    run_cli(
        [
            "factory", "init", "work", str(factory_dir),
            "--primary-provider", "agy", "--primary-model", "gemini-3.8-pro", "--primary-effort", "high",
            "--secondary-provider", "opencode", "--secondary-model", "deepseek-v3",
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

    pref = db.get_project_by_key("work", "project")
    assert pref is not None

    # Update project.toml with named role override + env_files
    eff = load_effective_project_config(pref)
    assert eff is not None
    eff["executors"]["reviewer"] = {"provider": "codex", "model": "gpt-5.4", "effort": "high"}
    eff["runtime"]["env_files"] = [".env"]
    write_project_file(pref, eff)

    # Local secrets write with 0600 permissions
    sec_path = write_local_secrets(pref, env={"SECRET_KEY": "s3cr3t"}, accounts={"admin": "a@b.c"})
    assert stat.S_IMODE(sec_path.stat().st_mode) == 0o600
    loaded_sec = read_local_secrets(pref)
    assert loaded_sec["env"]["SECRET_KEY"] == "s3cr3t"
    assert loaded_sec["accounts"]["admin"] == "a@b.c"

    # 4. Worktree task copies env_files and exposes role overrides in `task executors`
    wt_task = json.loads(
        run_cli(["task", "start", "wt-env", "--goal", "Verify env copy", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    wt_tree = Path(wt_task["worktree"])
    assert (wt_tree / ".env").read_text(encoding="utf-8") == "API_URL=http://localhost:8080\n"
    assert ".env" in wt_task["managed_files"]

    ex_out = json.loads(run_cli(["task", "executors", "wt-env", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert ex_out["roles"]["reviewer"]["provider"] == "codex"
    assert ex_out["roles"]["implementer"]["provider"] == "opencode"

    # 5. Attempts & messages telemetry in SQLite + snapshot totals
    tref, _st = db.get_task(pref.id, "wt-env")
    a1 = db.insert_attempt(
        tref.pk,
        stage="build",
        subkey="phase-1",
        role="implementer",
        provider="opencode",
        model="deepseek-v3",
        started_at="2026-12-08T10:00:00Z",
    )
    a1_done = db.finish_attempt(
        a1["id"],
        status="done",
        ended_at="2026-12-08T10:00:12Z",
        input_tokens=1200,
        output_tokens=300,
        summary="Phase 1 done",
    )
    assert a1_done is not None and a1_done["status"] == "done"

    a2 = db.insert_attempt(tref.pk, stage="review", subkey="reviewer-c1", role="reviewer", provider="codex", model="gpt-5.4")
    stopped = db.mark_running_attempts_stopped(tref.pk, reason="daemon restart")
    assert stopped == 1
    attempts = db.list_attempts(tref.pk)
    assert len(attempts) == 2 and attempts[1]["status"] == "stopped" and attempts[1]["error"] == "daemon restart"

    db.insert_message(tref.pk, channel="chat", role="user", stage="clarify", text="Start clarify")
    db.insert_message(tref.pk, channel="manager", role="assistant", stage="build", text="Phase 1 green")
    assert len(db.list_messages(tref.pk, channel="chat")) == 1
    assert len(db.list_messages(tref.pk)) == 2

    snap, _etag = build_global_snapshot()
    t_snap = snap["projects"][0]["tasks"][0]
    assert t_snap["totals"]["runs_count"] == 2
    assert t_snap["totals"]["total_tokens"] == 1500
    assert t_snap["totals"]["agent_seconds"] >= 12.0
    assert len(t_snap["attempts"]) == 2
    assert len(t_snap["messages"]) == 2

    # 6. Branch workspace mode (dirty refusal, busy guard, safe checkout & cleanup)
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    dirty_res = run_cli(["task", "start", "br-one", "--goal", "Branch task", "--workspace", "branch"], cwd=repo, state_dir=sdir)
    assert dirty_res.returncode != 0 and "dirty" in dirty_res.stderr
    (repo / "dirty.txt").unlink()

    br_task = json.loads(
        run_cli(["task", "start", "br-one", "--goal", "Branch task", "--workspace", "branch", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    assert br_task["workspace"] == "branch"
    assert Path(br_task["worktree"]).resolve() == repo.resolve()
    assert git_run(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo) == "runweld/br-one"

    # Second concurrent branch-mode task in same project MUST be refused
    busy_res = run_cli(["task", "start", "br-two", "--goal", "Second branch", "--workspace", "branch"], cwd=repo, state_dir=sdir)
    assert busy_res.returncode != 0 and "branch-workspace-busy" in busy_res.stderr

    # Cleanup on branch-mode task restores original branch and NEVER deletes the repo!
    from runweld.git_ops.worktree import cleanup_task_worktree
    br_ref, br_st = db.get_task(pref.id, "br-one")
    leftovers = cleanup_task_worktree(br_ref, br_st)
    assert leftovers == []
    assert repo.is_dir()
    assert git_run(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo) == "main"

    # 7. Self-sufficient project schema, validate, onboard --e2e/--env-file/--workspace, and run.toml e2e round-trip!
    schema = json.loads(run_cli(["project", "schema", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert "RUNWELD_PORT" in schema["env_vars"] and "RUNWELD_DATA_DIR" in schema["env_vars"], schema
    assert "e2e" in schema["files"]["project.toml"]["sections"]["runtime"], schema
    assert "build" in schema["files"]["project.toml"]["sections"]["checks"], schema
    driver = schema["browser_driver"]
    assert driver["command"] == "runweld review verify browser"
    for key, commands in (("web_app", ["up", "wait", "shot", "down"]), ("electron_cdp", ["attach", "pages", "wait", "shot", "down"])):
        steps = driver[key].split(" && ")
        assert all(step.startswith(driver["command"] + " ") for step in steps)
        assert [step.split()[4] for step in steps] == commands

    (repo / ".env").write_text("SAMPLE=1\n", encoding="utf-8")
    e2e_cmd = 'runweld review verify browser attach "${RUNWELD_PORT:?}"'
    onb_e2e = json.loads(
        run_cli(
            [
                "project",
                "onboard",
                "--factory",
                "work",
                "--port",
                "--data-dir",
                "--workspace",
                "worktree",
                "--env-file",
                ".env",
                "--build",
                "echo build",
                "--e2e",
                e2e_cmd,
                "--json",
            ],
            cwd=repo,
            state_dir=sdir,
            check=True,
        ).stdout
    )
    assert onb_e2e["settings"]["runtime"]["e2e"] == e2e_cmd, onb_e2e
    assert onb_e2e["settings"]["runtime"]["env_files"] == [".env"], onb_e2e
    assert onb_e2e["settings"]["checks"]["build"] == "echo build", onb_e2e

    val_ok = json.loads(run_cli(["project", "validate", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert val_ok["ok"] is True and val_ok["errors"] == [], val_ok

    # Starting a task MUST preserve runtime.e2e inside <task>/run.toml and loaded state!
    from runweld.state.store import effective_task_run, load_state, read_task_run_toml, resolve_task_ref
    e2e_task = json.loads(
        run_cli(["task", "start", "e2e-check", "--goal", "Verify e2e propagation", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    run_toml_text = Path(e2e_task["run_file"]).read_text(encoding="utf-8")
    assert "e2e =" in run_toml_text and "browser attach" in run_toml_text, run_toml_text
    tref_e2e = resolve_task_ref(task_id="e2e-check", cwd=Path(e2e_task["worktree"]))
    parsed_run, _ = read_task_run_toml(tref_e2e.task_dir)
    assert parsed_run["runtime"]["e2e"] == e2e_cmd, parsed_run
    eff_run, _, _ = effective_task_run(tref_e2e.task_dir, load_state(tref_e2e))
    assert eff_run["runtime"]["e2e"] == e2e_cmd, eff_run

    # Validation MUST fail when command uses RUNWELD_PORT while runtime.port is false!
    run_cli(["project", "onboard", "--factory", "work", "--no-port", "--json"], cwd=repo, state_dir=sdir, check=True)
    val_bad = run_cli(["project", "validate", "--json"], cwd=repo, state_dir=sdir)
    assert val_bad.returncode == 1, val_bad.stdout
    val_bad_data = json.loads(val_bad.stdout)
    assert val_bad_data["ok"] is False and any("RUNWELD_PORT" in e for e in val_bad_data["errors"]), val_bad_data

print("ok")
PY
