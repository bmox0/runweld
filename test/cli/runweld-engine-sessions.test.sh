#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
from pathlib import Path
import tempfile

from v9_helpers import init_state_env, make_repo, onboard_repo, run_cli
from runweld.engine.sessions import prior_session, save_session_record, session_record
from runweld.runners import RunRequest
from runweld.state import db


with tempfile.TemporaryDirectory(prefix="runweld-sessions-test-") as tmp:
    tmp = Path(tmp).resolve()
    state_dir = init_state_env(tmp)
    repo = make_repo(tmp)
    onboard_repo(repo, state_dir=state_dir)
    project = db.get_project_by_key("work", "project")

    def task(task_id):
        run_cli(["task", "start", task_id, "--goal", "Fixture"], cwd=repo, state_dir=state_dir, check=True)
        ref, state = db.get_task(project.id, task_id)
        state["plan"]["phases"] = [
            {"n": 1, "territory": ["src/a.py"], "grants": []},
            {"n": 2, "territory": ["src/b.py"], "grants": []},
        ]
        return ref, state

    ref, state = task("session-test")
    other_ref, other_state = task("other-task")

    def attempt(
        subkey, expected, *, output, stage="build", role="implementer", task_ref=ref, st=state,
        provider="codex", model="model-a", effort="high", explicit=None,
        status="done", rejected=None, legacy=False, prompt="Current brief", cycle_id=1, **options,
    ):
        options.setdefault("full_access", not options.get("read_only"))
        req = RunRequest(prompt=prompt, cwd=task_ref.worktree, model=model, effort=effort, **options)
        record, assignment, repair = session_record(st, req, stage=stage, subkey=subkey, role=role, binary="/usr/bin/true")
        selected = prior_session(
            task_ref, req, record, provider=provider, stage=stage, role=role,
            assignment=assignment, repair=repair, repair_session=explicit, cycle_id=cycle_id,
        )
        assert selected == expected, f"build#session-scope: {subkey} selected {selected!r}, expected {expected!r}"
        row = db.insert_attempt(
            task_ref.pk, stage=stage, subkey=subkey, role=role, provider=provider,
            model=model, effort=effort, session_id=output,
        )
        if not legacy and prompt.strip():
            save_session_record(task_ref, row["id"], record)
        db.finish_attempt(row["id"], status=status, result_json=rejected)
        return req

    # build#session-scope — each phase starts fresh and retains only its own context after a grant.
    attempt("phase-1", None, output="first", status="waiting_human")
    attempt("phase-2", None, output="second")
    state["plan"]["phases"][0]["grants"] = ["shared.py"]
    req = attempt("phase-1", "first", output="first", prompt="Current brief: also edit shared.py")
    assert req.prompt == "Current brief: also edit shared.py"
    attempt("phase-2", "second", output="second")

    # build#session-scope — repairs receive the current brief and may reuse rejected output context.
    attempt("phase-2", "second", output="second", status="failed",
            rejected={"repair_errors": ["missing checks"], "text": "{}"})
    brief_dir = ref.task_dir / "briefs"
    brief_dir.mkdir(exist_ok=True)
    (brief_dir / "phase-2.md").write_text("Current phase two brief", encoding="utf-8")
    req = attempt("phase-2-repair-1", "second", output="second", explicit="second", prompt="Include the missing checks")
    assert req.prompt == "Current phase two brief\n\nInclude the missing checks"

    # build#session-scope — fixes and rounds share one separate task-scoped session.
    attempt("fix-c1-1", None, stage="review", output="fixer")
    attempt("round-1", "fixer", output="fixer")
    attempt("phase-1", None, task_ref=other_ref, st=other_state, explicit="first", output="other")

    # build#session-scope — each assessment starts fresh, even if offered a different assessment's ID.
    for stage, role, keys in (
        ("review", "reviewer", ["review-c1", "review-c1-recheck"]),
        ("judge", "judge", ["judge-c1", "judge-c1-v2"]),
    ):
        attempt(keys[0], None, stage=stage, role=role, output="initial", read_only=True)
        attempt(keys[1], None, stage=stage, role=role, output="fresh", explicit="initial", read_only=True)

    (brief_dir / "judge-cycle-1.md").write_text("Current judge brief", encoding="utf-8")
    req = attempt(
        "judge-c1-v2-repair-1", None, stage="judge", role="judge", read_only=True,
        output="fresh-repair", explicit="fresh", prompt="Correct the verdict format",
    )
    assert req.prompt == "Current judge brief\n\nCorrect the verdict format"

    state["plan"]["phases"][0]["grants"] = []
    attempt("phase-1", None, output="narrower", full_access=True)
    attempt("phase-1", None, output="workspace", full_access=False, explicit="narrower")
    attempt("phase-2", None, output="empty-brief", prompt=" ")

    # Provider errors supersede older context and are distinct from repairable validation.
    attempt("phase-1", "workspace", output="workspace", status="failed", full_access=False)
    (brief_dir / "phase-1.md").write_text("Current phase one brief", encoding="utf-8")
    attempt("phase-1-repair-1", None, output="blocked", explicit="workspace", status="failed", full_access=False)
    attempt("phase-1", None, output="fresh")

    # Missing permission evidence and executor changes prevent reuse.
    attempt("phase-2", None, output="legacy", legacy=True)
    attempt("phase-2", None, output="current")
    attempt("phase-2", None, output="different-provider", provider="opencode")
    attempt("phase-2", None, output="different-model", provider="opencode", model="model-b")
    attempt("phase-2", None, output="different-effort", provider="opencode", model="model-b", effort="low")

print("ok")
PY
