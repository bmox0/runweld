#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import json
from pathlib import Path
import sys
import tempfile
import tomllib

sys.path[:0] = [str(Path("test/cli").resolve()), str(Path("src").resolve())]
from v9_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli
from runweld.state import db
from runweld.state.schema import NAMED_AGENT_ROLES, resolve_role_executor
from runweld.state.store import load_state, mutate_state, resolve_task_ref

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    sdir = init_state_env(tmp)
    repo = make_repo(tmp)
    fdir = onboard_repo(repo, state_dir=sdir)
    pcfg = fdir / "projects" / repo.name / "project.toml"

    def cli(*args, cwd=repo):
        return run_cli(list(args), cwd=cwd, state_dir=sdir, check=True).stdout

    def data(*args, cwd=repo):
        return json.loads(cli(*args, "--json", cwd=cwd))

    def fails(code, *args, cwd=repo):
        result = run_cli(list(args), cwd=cwd, state_dir=sdir)
        assert result.returncode and code in result.stderr, result.stderr

    def start(task, *args):
        return data("task", "start", task, "--goal", "Choose model assignments", *args)

    def assignments(payload):
        return {(row["role"], row.get("scope")): row for row in payload["assignments"]}

    cli("profile", "add", "preset", "--default", "--provider", "codex", "--model", "base",
        "--effort", "high", "--planner-model", "preset-planner", "--reviewer-model", "preset-reviewer")
    cli("profile", "add", "other", "--provider", "other-provider", "--model", "other-base",
        "--implementer-model", "profile-impl")
    with pcfg.open("a") as f:
        f.write('\n[executors.judge]\nmodel = "project-judge"\n'
                '\n[executors.lander]\nprovider = "other-provider"\nmodel = "project-land"\n'
                'effort = "medium"\n')

    start("ordinary", "--profile", "preset")
    ordinary = data("task", "executors", "ordinary")
    assert ordinary["roles"]["judge"]["model"] == "project-judge", ordinary
    assert ordinary["roles"]["planner"]["model"] == "preset-planner", ordinary
    assert ordinary["roles"]["reviewer"]["model"] == "preset-reviewer", ordinary

    all_role_flags = [flag for role in NAMED_AGENT_ROLES
                      for flag in (f"--{role}-provider", "codex", f"--{role}-model", role)]
    cli("profile", "add", "all-roles", *all_role_flags)
    start("explicit", "--profile", "all-roles")
    explicit = data("task", "executors", "explicit")
    assert "default" not in explicit["executors"] and set(explicit["roles"]) == set(NAMED_AGENT_ROLES)
    cli("profile", "use", "all-roles", "--project")

    tref = resolve_task_ref(cwd=repo, task_id="ordinary")
    with mutate_state(tref) as state:
        state["status"] = "completed"
        state["run"]["executors"] = {
            "primary": {"provider": "codex", "model": "historic-primary"},
            "secondary": {"provider": "codex", "model": "historic-secondary"},
        }
    legacy = data("task", "executors", "ordinary")
    assert legacy["roles"]["reviewer"]["model"] == "historic-secondary"
    assert legacy["roles"]["planner"]["model"] == "historic-primary"

    pair = ("--primary", "primary-model", "--secondary", "secondary-model")
    fails("provider", "task", "start", "bad", "--goal", "Missing provider", *pair)
    fcfg = fdir / "factory.toml"
    original_factory, original_project = fcfg.read_text(), pcfg.read_text()
    fcfg.write_text('name = "personal"\n')
    pcfg.write_text("\n".join(line for line in original_project.splitlines() if not line.startswith("profile = ")))
    no_default = start("no-default", *pair, "--provider", "codex")
    no_default_file = Path(no_default["run_file"])
    assert set(tomllib.loads(no_default_file.read_text())["executors"]) == {"judge", "lander"}
    for role in ("judge", "lander"):
        cli("task", "config", "reset", "no-default", "--role", role)
    assert "executors" not in tomllib.loads(no_default_file.read_text())
    plain = data("task", "executors", "no-default")
    assert "effort" not in plain["roles"]["reviewer"]
    assert {key for key, row in assignments(plain).items() if row["model"] == "primary-model"} == {
        ("planner", None), ("judge", None), ("reviewer", "full"),
    }
    assert {key for key, row in assignments(plain).items() if row["model"] == "secondary-model"} == {
        ("scout", None), ("prototyper", None), ("implementer", None), ("verifier", None),
        ("lander", None), ("reporter", None), ("reviewer", "delta"),
    }
    assert not any(row["override"] for row in plain["assignments"])
    no_default_tree = Path(no_default["worktree"])
    cli("task", "setup", "--preview", cwd=no_default_tree)
    cli("profile", "add", "standalone", "--provider", "codex", "--model", "profile-base")
    cli("profile", "use", "standalone", "no-default")
    assert data("task", "config", "check", cwd=no_default_tree)["ok"]
    assert data("task", "executors", cwd=no_default_tree)["roles"]["planner"]["model"] == "profile-base"
    cli("clarify", "skip", "--by", "Fixture", "--words", "skip", cwd=no_default_tree)
    cli("profile", "use", "standalone", "no-default")
    cli("prototype", "skip", "--by", "Fixture", "--words", "skip", cwd=no_default_tree)
    fcfg.write_text(original_factory)
    pcfg.write_text(original_project)
    cli("profile", "use", "preset", "--project")

    for flags, error in [
        (("--primary", "one"), "--secondary"),
        (("--primary", "", "--secondary", "two"), "--primary"),
        ((*pair, "--profile", "preset"), "--profile"),
        ((*pair, "--model", "one"), "--model"),
        ((*pair, "--scout-provider", "other-provider"), "without setting model"),
        ((*pair, "--lander-provider", "codex"), "--lander-model"),
    ]:
        fails(error, "task", "start", "bad", "--goal", "Invalid tier input", *flags)
        assert not git_run(["branch", "--list", "runweld/bad"], cwd=repo)
        assert not list(sdir.glob("tasks/*/*/*-bad"))
        assert db.get_task(tref.project.id, "bad") is None

    first = start("tiered", *pair, "--reviewer-model", "secondary-model",
                  "--implementer-model", "task-impl", "--no-implementer-effort",
                  "--lander-effort", "low", "--judge-model", "task-judge")
    tree, tdir = Path(first["worktree"]), Path(first["task_dir"])
    run_file = Path(first["run_file"])
    raw = tomllib.loads(run_file.read_text())
    assert "profile" not in raw and set(raw["executors"]) == {"reviewer", "implementer", "judge", "lander"}, raw
    assert raw["tiers"] == {"primary": "primary-model", "secondary": "secondary-model",
                            "provider": "codex", "effort": "high"}, raw

    ex = data("task", "executors", cwd=tree)
    assert set(ex["roles"]) == set(NAMED_AGENT_ROLES)
    rows = assignments(ex)
    assert len(rows) == 10 and len(ex["assignments"]) == 10, ex
    assert {key for key, row in rows.items() if row["tier"] == "primary"} == {
        ("planner", None), ("judge", None), ("reviewer", "full"),
    }, rows
    assert rows[("reviewer", "full")]["override"] and rows[("reviewer", "delta")]["override"]
    assert ex["roles"]["reviewer"]["model"] == "secondary-model"
    assert rows[("implementer", None)]["model"] == "task-impl" and "effort" not in rows[("implementer", None)]
    assert ex["roles"]["judge"]["model"] == "task-judge"
    assert ex["roles"]["lander"] == {"provider": "other-provider", "model": "project-land", "effort": "low"}
    assert cli("task", "executors", cwd=tree).count("· override") == 5
    assert "Reviewer Full [Primary] — secondary-model (high) · override" in cli("task", "config", "show", cwd=tree)
    assert assignments(data("task", "config", "check", cwd=tree)) == rows
    assert resolve_role_executor(raw, "reviewer", reviewer_scope="delta")["model"] == "secondary-model"

    cli("clarify", "skip", "--by", "Fixture", "--words", "skip", cwd=tree)
    cli("prototype", "skip", "--by", "Fixture", "--words", "skip", cwd=tree)
    (tdir / "plan.md").write_text("# Tier preview [run#tier-preview]\n\n## Phases\n\n### Phase 1: Example\n"
                                 "Territory: src/app.py\nWaits: none\n\n## Done\n\n1. App works — you check\n")
    (tdir / "summary.md").write_text("Exercise task executor selection.\n")
    run_file.write_text(run_file.read_text() + '\n[run]\nfixture = "keep"\n"build.mode" = "fast"\n'
                        'options = { "cache.size" = 1.25 }\n')
    cli("plan", "compile", cwd=tree)
    candidate = data("plan", "review", cwd=tree)
    assert assignments(candidate) == rows
    assert "Reviewer Delta [Secondary] — secondary-model (high) · override" in cli("plan", "review", cwd=tree)
    approve = ("plan", "approve", "--by", "Fixture", "--words", "approved", "--revision")
    valid_draft = run_file.read_text()
    tiered_ref = resolve_task_ref(cwd=tree)
    draft_state = load_state(tiered_ref)
    for field in ("modle", "full.model"):
        invalid_draft = valid_draft.replace(
            '[executors.reviewer]\nmodel = "secondary-model"', f'[executors.reviewer]\n{field} = "pinned"',
        )
        assert invalid_draft != valid_draft
        run_file.write_text(invalid_draft)
        error = f"unknown executor field executors.reviewer.{field.split('.')[0]}"
        for command in (
            ("task", "executors"), ("task", "config", "check"), ("plan", "review"),
            (*approve, candidate["revision"]), ("task", "config", "reset", "--role", "implementer"),
        ):
            fails(error, *command, cwd=tree)
            assert run_file.read_text() == invalid_draft
            assert load_state(tiered_ref) == draft_state
    run_file.write_text(valid_draft)
    run_file.write_text(run_file.read_text().replace('primary = "primary-model"', 'primary = "changed-primary"'))
    fails("review-stale", *approve, candidate["revision"], cwd=tree)
    run_file.write_text(run_file.read_text().replace('primary = "changed-primary"', 'primary = "secondary-model"'))
    equal_override = data("plan", "review", cwd=tree)
    assert all(assignments(equal_override)[("reviewer", scope)]["override"] for scope in ("full", "delta"))
    assert tomllib.loads(run_file.read_text())["executors"]["implementer"]["effort"] is False
    cli("task", "config", "reset", "tiered", "--role", "reviewer", cwd=tree)
    assert tomllib.loads(run_file.read_text())["run"] == {
        "fixture": "keep", "build.mode": "fast", "options": {"cache.size": 1.25},
    }
    assert data("plan", "review", cwd=tree)["roles"] == equal_override["roles"]
    fails("review-stale", *approve, equal_override["revision"], cwd=tree)
    run_file.write_text(run_file.read_text()
                        .replace('primary = "secondary-model"', 'primary = "changed-primary"')
                        .replace('secondary = "secondary-model"', 'secondary = "changed-secondary"'))
    candidate = data("plan", "review", cwd=tree)
    rows = assignments(candidate)
    assert rows[("reviewer", "full")]["model"] == "changed-primary" and not rows[("reviewer", "full")]["override"]
    assert rows[("reviewer", "delta")]["model"] == "changed-secondary" and not rows[("reviewer", "delta")]["override"]
    assert rows[("implementer", None)]["override"] and "effort" not in rows[("implementer", None)]
    assert candidate["roles"]["reviewer"]["model"] == "changed-primary"
    approved = data(*approve, candidate["revision"], cwd=tree)
    frozen_run = run_file.read_text()
    snapshot = Path(approved["snapshot_dir"]) / "run.toml"
    assert snapshot.read_text() == frozen_run
    cli("profile", "use", "other", "--project")
    run_file.write_text(frozen_run.replace('provider = "codex"', 'provider = "new-provider"'))
    edited = run_file.read_text()
    with mutate_state(tiered_ref) as state:
        state["stage"] = "spec"
    fails("frozen", "task", "config", "reset", "tiered", "--role", "reviewer", cwd=tree)
    fails("frozen", "profile", "use", "other", "tiered", cwd=tree)
    with mutate_state(tiered_ref) as state:
        state["stage"] = "build"
    ex = data("task", "executors", cwd=tree)
    assert ex["drifted"] and "(approved)" in ex["source"] and assignments(ex) == rows
    assert assignments(data("plan", "review", cwd=tree))[("reviewer", "full")]["provider"] == "new-provider"
    assert run_file.read_text() == edited and snapshot.read_text() == frozen_run

    cli("profile", "use", "preset", "--project")
    switched = start("switched", *pair, "--provider", "other-provider",
                     "--implementer-model", "task-impl", "--reviewer-model", "task-reviewer")
    switched_cfg = data("task", "config", "show", "switched")["config"]
    assert switched_cfg["tiers"]["provider"] == "other-provider" and "effort" not in switched_cfg["tiers"]
    switched_ref = resolve_task_ref(cwd=repo, task_id="switched")
    with mutate_state(switched_ref) as state:
        state["stage"] = "spec"
    assert data("task", "config", "reset", "switched", "--role", "reviewer")["reset"]
    cli("profile", "use", "other", "switched")
    assert load_state(switched_ref)["stage"] == "spec"
    switched_run = Path(switched["run_file"])
    assert "tiers" not in tomllib.loads(switched_run.read_text())
    assert data("task", "executors", "switched")["roles"]["implementer"]["model"] == "task-impl"
    fails("tiered", "task", "config", "reset", "switched", "--role", "implementer")

    no_default_file.write_text(no_default_file.read_text() + '\n[executors.secondary]\nmodel = "legacy"\n')
    fails("legacy executor key", "task", "config", "check", "no-default")

print("[run#task-model-tiers] [run#tier-preview] Task tier selection, reset, approval and preview")
PY
