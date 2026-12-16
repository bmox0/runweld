#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
from pathlib import Path
import json
import os
import stat
import tempfile

from v9_helpers import git_run, make_repo, run_cli, stop_test_runtime

from runweld.factory.config import (
    load_effective_project_config,
    read_local_secrets,
    write_local_secrets,
    write_project_file,
)
from runweld.prompts import list_prompt_templates, render_prompt
from runweld.state import db
from runweld.state.schema import (
    ALL_EXECUTOR_KEYS,
    DEFAULT_EXECUTOR_KEY,
    NAMED_AGENT_ROLES,
    STAGES,
    resolve_role_executor,
    validate_env_files,
    validate_executors,
)
from runweld.ui.snapshot import build_global_snapshot

# 0. Stage 1 constants: 8 stages, explicit 9 named agent roles (no manager, no primary/secondary)
assert STAGES == ("clarify", "prototype", "plan", "build", "review", "judge", "human-gate", "finish")
assert DEFAULT_EXECUTOR_KEY == "default"
assert NAMED_AGENT_ROLES == (
    "scout",
    "planner",
    "prototyper",
    "implementer",
    "reviewer",
    "verifier",
    "judge",
    "lander",
    "reporter",
)
assert ALL_EXECUTOR_KEYS == ("default", *NAMED_AGENT_ROLES)

# 1. Prompt templates exist and render cleanly (manager.md removed)
templates = list_prompt_templates()
assert "manager.md" not in templates, "dead manager.md prompt must be removed"
for expected in (
    "implementer-phase.md",
    "implementer-fix.md",
    "implementer-round.md",
    "reviewer.md",
    "verifier.md",
    "judge.md",
    "planner.md",
    "lander.md",
    "reporter.md",
    "handoff.md",
):
    assert expected in templates, f"missing template {expected}"

rendered = render_prompt("planner", task_id="demo", project="work/app", goal="Ship it", stage="plan")
assert "demo" in rendered and "Ship it" in rendered and "{{task_id}}" not in rendered
rendered_judge = render_prompt("judge", task_id="demo", cycle_id=1, executor="codex / gpt-5", worktree="/tmp", branch="b", head="abc", spec_file="s", plan_file="p")
assert "Gate level" not in rendered_judge and "{{gate_level}}" not in rendered_judge

# 2. Explicit named role executor validation & resolution
# 2a. Legacy primary/secondary keys rejected with migration hint
legacy_errs = validate_executors(
    {
        "primary": {"provider": "agy", "model": "gemini-3.8-pro"},
        "secondary": {"provider": "opencode", "model": "deepseek-v3"},
    }
)
assert legacy_errs and any("legacy" in e and "[executors.default]" in e for e in legacy_errs), legacy_errs

# 2b. Dead manager role rejected
mgr_errs = validate_executors(
    {
        "default": {"provider": "opencode", "model": "deepseek-v3"},
        "manager": {"provider": "opencode", "model": "deepseek-v3"},
    }
)
assert mgr_errs and any("manager" in e for e in mgr_errs), mgr_errs

# 2c. Cross-provider override without model clears inherited model & effort & fails validation;
#     cross-provider override WITH model but WITHOUT effort does NOT leak default's effort!
leak_cfg = {
    "executors": {
        "default": {"provider": "opencode", "model": "deepseek-v3", "effort": "high"},
        "verifier": {"provider": "agy"},  # switches provider without model -> must NOT inherit deepseek-v3 or high
    }
}
leak_errs = validate_executors(leak_cfg["executors"])
assert leak_errs and any("verifier" in e and "model" in e for e in leak_errs), leak_errs
assert resolve_role_executor(leak_cfg, "verifier") == {"provider": "agy"}

cross_effort_cfg = {
    "executors": {
        "default": {"provider": "opencode", "model": "deepseek-v3", "effort": "high"},
        "reviewer": {"provider": "codex", "model": "gpt-5.4"},  # explicit model, NO effort -> must NOT inherit "high"
    }
}
assert validate_executors(cross_effort_cfg["executors"]) == []
assert resolve_role_executor(cross_effort_cfg, "reviewer") == {"provider": "codex", "model": "gpt-5.4"}

# 2d. Valid [executors.default] + explicit role overrides resolve strictly with zero cycle magic
cfg = {
    "executors": {
        "default": {"provider": "opencode", "model": "deepseek-v3"},
        "planner": {"provider": "agy", "model": "gemini-3.8-pro", "effort": "high"},
        "reviewer": {"provider": "codex", "model": "gpt-5.4", "effort": "xhigh"},
        "judge": {"provider": "agy", "model": "gemini-3.8-pro", "effort": "high"},
    }
}
assert validate_executors(cfg["executors"]) == []
assert resolve_role_executor(cfg, "planner")["model"] == "gemini-3.8-pro"
assert resolve_role_executor(cfg, "implementer")["model"] == "deepseek-v3"
assert resolve_role_executor(cfg, "scout")["model"] == "deepseek-v3"
assert resolve_role_executor(cfg, "reviewer")["provider"] == "codex"
assert resolve_role_executor(cfg, "judge")["provider"] == "agy"

# 2e. All 9 named roles explicit without [executors.default] passes validation
all_explicit = {role: {"provider": "codex", "model": "gpt-5.4"} for role in NAMED_AGENT_ROLES}
assert validate_executors(all_explicit) == []
missing_one = {role: {"provider": "codex", "model": "gpt-5.4"} for role in NAMED_AGENT_ROLES if role != "scout"}
missing_errs = validate_executors(missing_one)
assert missing_errs and any("scout" in e for e in missing_errs), missing_errs

# 2f. Read-only compatibility fallback for historical frozen snapshots containing primary/secondary
legacy_snapshot = {
    "executors": {
        "primary": {"provider": "agy", "model": "gemini-3.8-pro", "effort": "high"},
        "secondary": {"provider": "opencode", "model": "deepseek-v3"},
        "reviewer": {"provider": "codex", "model": "gpt-5.4"},
    }
}
assert resolve_role_executor(legacy_snapshot, "planner")["model"] == "gemini-3.8-pro"
assert resolve_role_executor(legacy_snapshot, "judge")["model"] == "gemini-3.8-pro"
assert resolve_role_executor(legacy_snapshot, "implementer")["model"] == "deepseek-v3"
assert resolve_role_executor(legacy_snapshot, "scout")["model"] == "deepseek-v3"
assert resolve_role_executor(legacy_snapshot, "reviewer")["model"] == "gpt-5.4"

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
            "--provider", "opencode", "--model", "deepseek-v3",
            "--planner-provider", "agy", "--planner-model", "gemini-3.8-pro", "--planner-effort", "high",
            "--judge-provider", "agy", "--judge-model", "gemini-3.8-pro", "--judge-effort", "high",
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
    assert ex_out["executors"]["default"]["provider"] == "opencode"
    assert ex_out["roles"]["reviewer"]["provider"] == "codex"
    assert ex_out["roles"]["implementer"]["provider"] == "opencode"
    assert ex_out["roles"]["planner"]["provider"] == "agy"
    assert ex_out["roles"]["scout"]["provider"] == "opencode"
    assert "manager" not in ex_out["roles"]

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

    # 8. Legacy SQLite state compatibility regressions (stage=="spec", gate_level, legacy primary/secondary snapshots)
    from runweld.engine.handoff import render_durable_handoff_markdown
    from runweld.engine.next_router import _route_task
    from runweld.state.store import mutate_state
    from runweld.workflow.report import write_task_report

    # Restore valid port setting before creating legacy regression tasks
    run_cli(["project", "onboard", "--factory", "work", "--port", "--json"], cwd=repo, state_dir=sdir, check=True)

    # 8a. Legacy SQLite task in stage == "spec" routed by next, normalized in snapshot, migrated by plan start|compile|approve
    leg_spec_out = json.loads(
        run_cli(["task", "start", "legacy-spec", "--goal", "Legacy spec task", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    leg_spec_tree, leg_spec_dir = Path(leg_spec_out["worktree"]), Path(leg_spec_out["task_dir"])
    leg_spec_ref = resolve_task_ref(task_id="legacy-spec", cwd=leg_spec_tree)
    with mutate_state(leg_spec_ref) as lst:
        lst["stage"] = "spec"
        lst["history"].append({"stage": "spec", "action": "spec.start", "detail": "legacy", "at": "2026-12-01T00:00:00Z"})
    nxt_leg = json.loads(run_cli(["next", "legacy-spec", "--json"], cwd=leg_spec_tree, state_dir=sdir, check=True).stdout)
    assert nxt_leg["actions"], nxt_leg
    snap_leg, _ = build_global_snapshot()
    leg_snap_task = next(t for p in snap_leg["projects"] for t in p["tasks"] if t["id"] == "legacy-spec")
    assert "plan" in leg_snap_task["stage_history"] and "spec" not in leg_snap_task["stage_history"], leg_snap_task["stage_history"]
    run_cli(["plan", "start", "legacy-spec"], cwd=leg_spec_tree, state_dir=sdir, check=True)
    assert load_state(leg_spec_ref)["stage"] == "plan"
    # Also test direct migration from stage == "spec" via plan compile & plan approve
    with mutate_state(leg_spec_ref) as lst:
        lst["stage"] = "spec"
    (leg_spec_dir / "plan.md").write_text(
        "# Legacy Spec Plan\n\nGate: small\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Ok — you check\n",
        encoding="utf-8",
    )
    (leg_spec_dir / "summary.md").write_text("Legacy migration summary.\n", encoding="utf-8")
    run_cli(["plan", "compile", "legacy-spec"], cwd=leg_spec_tree, state_dir=sdir, check=True)
    assert load_state(leg_spec_ref)["stage"] == "plan"
    rev_leg = json.loads(run_cli(["plan", "review", "legacy-spec", "--json"], cwd=leg_spec_tree, state_dir=sdir, check=True).stdout)["revision"]
    with mutate_state(leg_spec_ref) as lst:
        lst["stage"] = "spec"
    app_leg = json.loads(
        run_cli(["plan", "approve", "legacy-spec", "--revision", rev_leg, "--by", "Oleg", "--words", "migrate", "--json"], cwd=leg_spec_tree, state_dir=sdir, check=True).stdout
    )
    assert app_leg["stage"] == "build"

    # 8b. Legacy SQLite task with `gate_level` loads cleanly through snapshot, report, handoff, and next_router
    with mutate_state(leg_spec_ref) as lst:
        lst["plan"]["gate_level"] = "small"
        lst["review"]["cycles"] = [{
            "id": 1, "round": None, "gate_level": "normal", "head": lst["base"],
            "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
        }]
    snap_gl, _ = build_global_snapshot()
    gl_task = next(t for p in snap_gl["projects"] for t in p["tasks"] if t["id"] == "legacy-spec")
    assert "gate_level" not in gl_task["plan"], gl_task["plan"]
    rep_path = write_task_report(leg_spec_ref, load_state(leg_spec_ref))
    rep_txt = rep_path.read_text(encoding="utf-8")
    assert "Gate:" not in rep_txt and "gate_level" not in rep_txt, rep_txt
    ho_txt, _ho_sum = render_durable_handoff_markdown(leg_spec_ref, load_state(leg_spec_ref))
    assert "Gate level" not in ho_txt and "gate_level" not in ho_txt, ho_txt
    routed_gl = _route_task(leg_spec_ref, load_state(leg_spec_ref))
    assert routed_gl["id"] == "legacy-spec"

    # 8c. Legacy frozen snapshots with primary/secondary (both approved AND closed-unapproved)
    legacy_execs = {
        "primary": {"provider": "agy", "model": "gemini-3.8-pro", "effort": "high"},
        "secondary": {"provider": "opencode", "model": "deepseek-v3"},
    }
    # Approved task with legacy executors in frozen state['run']
    with mutate_state(leg_spec_ref) as lst:
        lst["run"]["executors"] = dict(legacy_execs)
    ex_leg_app = json.loads(run_cli(["task", "executors", "legacy-spec", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert ex_leg_app["roles"]["planner"]["model"] == "gemini-3.8-pro"
    assert ex_leg_app["roles"]["implementer"]["model"] == "deepseek-v3"
    chk_leg_app = json.loads(run_cli(["task", "config", "check", "legacy-spec", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert chk_leg_app["ok"] is True, chk_leg_app

    # Closed-unapproved task (`status == "completed"`, `plan.approved == None`) with legacy executors
    leg_closed_out = json.loads(
        run_cli(["task", "start", "legacy-closed", "--goal", "Closed unapproved legacy", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    leg_closed_ref = resolve_task_ref(task_id="legacy-closed", cwd=Path(leg_closed_out["worktree"]))
    run_cli(
        ["task", "complete", "legacy-closed", "--by", "Oleg", "--reason", "Done early"],
        cwd=repo, state_dir=sdir, env={"RUNWELD_HC_BIN": "/nonexistent-hc"}, check=True,
    )
    with mutate_state(leg_closed_ref) as lst:
        lst["run"]["executors"] = dict(legacy_execs)
    ex_leg_cls = json.loads(run_cli(["task", "executors", "legacy-closed", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert ex_leg_cls["roles"]["judge"]["model"] == "gemini-3.8-pro"
    assert ex_leg_cls["roles"]["reporter"]["model"] == "deepseek-v3"
    chk_leg_cls = json.loads(run_cli(["task", "config", "check", "legacy-closed", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert chk_leg_cls["ok"] is True, chk_leg_cls
    snap_leg2, _ = build_global_snapshot()
    cls_snap = next(t for p in snap_leg2["projects"] for t in p["tasks"] if t["id"] == "legacy-closed")
    assert cls_snap["roles"]["planner"]["model"] == "gemini-3.8-pro"
    assert cls_snap["roles"]["implementer"]["model"] == "deepseek-v3"

    stop_test_runtime(repo, sdir)

print("ok")
PY
