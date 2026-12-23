"""Validate attempt recovery evidence and apply guarded results once."""

from __future__ import annotations

from contextlib import contextmanager, suppress
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable

from runweld.core.io import sha256_json
from runweld.core.models import TaskRef
from runweld.core.schema import resolve_role_executor, utc_now
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha, is_ancestor, require_on_branch
from runweld.runners import DEFAULT_REGISTRY, RunnerRegistry
from runweld.state import db
from runweld.state.store import load_state, read_task_run_toml, task_worktree_path
from runweld.workflow.dispatch import run_workflow_commands
from runweld.workflow.review import _open_fix, _review_assignment


_ASSESSED_SCHEMAS = {"reviewer", "verifier", "baseline_verifier", "judge", "planner_turn", "scout", "prototyper"}


def _file_digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _non_executor_run(run_cfg: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in run_cfg.items() if key not in ("profile", "tiers", "executors")}


def planner_artifacts(task_ref: TaskRef, stage: str, action: str = "") -> dict[str, str | None]:
    names = {
        "clarify": ("spec.md", "plan.md", "summary.md", "run.toml"),
        "prototype": ("spec.md", "plan.md", "summary.md", "run.toml"),
        "spec": ("spec.md",),
        "plan": ("spec.md", "plan.md", "summary.md", "run.toml"),
    }.get(stage, ())
    artifacts = {name: _file_digest(task_ref.task_dir / name) for name in names}
    if artifacts.get("run.toml") and action in ("spawn_scouts", "spawn_prototyper"):
        with suppress(RunweldError):
            run_cfg, _ = read_task_run_toml(task_ref.task_dir, direct=True)
            artifacts["run.toml"] = sha256_json(_non_executor_run(run_cfg))
    return artifacts


def assignment_scope(task_ref: TaskRef, st: dict[str, Any], schema: str, subkey: str) -> str:
    plan = st["plan"]
    spec = st["spec"]
    # A new executor selection leaves previously reserved preparation work recoverable.
    draft = not plan["approved"] and schema in ("planner_turn", "scout", "prototyper", "baseline_verifier")
    inputs: list[Any] = [
        st["status"], st["stage"], st["branch"], st["base"],
        _non_executor_run(st["run"]) if draft else st["run"], st["worktree"],
        spec["approved"], plan["approved"],
    ]
    if spec["approved"]:
        from runweld.spec.engine import verify_approved_spec_digest

        verify_approved_spec_digest(st, task_ref.task_dir / "spec.md")
    if plan["approved"]:
        from runweld.workflow.spec_plan import compute_live_plan_revision

        if compute_live_plan_revision(task_ref.task_dir, st) != plan["approved"]["revision"]:
            raise RunweldError("plan-drifted", "the plan, summary, or run configuration differs from the approved revision")

    cycles = st["review"]["cycles"]
    cycle = cycles[-1] if cycles else {}
    judge = st["judge"]
    if schema == "implementer_phase":
        inputs.append(next((p for p in plan["phases"] if f"phase-{p['n']}" == subkey), None))
    elif schema == "implementer_round":
        rnd = next((r for r in st["rounds"] if f"round-{r['n']}" == subkey), {})
        inputs.extend([rnd, [
            {key: value for key, value in note.items() if key != "source"}
            for note in st["notes"] if note["n"] in rnd.get("notes", [])
        ]])
    elif schema in {"implementer_fix", "reviewer", "verifier"}:
        inputs.extend([cycle.get("id"), cycle.get("fixes"), judge["verdicts"]])
        if schema == "verifier":
            inputs.extend([plan["done_cases"], cycle.get("results")])
    elif schema == "judge":
        inputs.extend([
            cycle,
            (st.get("review") or {}).get("deviations") or [],
            judge["verdicts"],
            judge["pending_question"],
            st["decisions"],
        ])
    elif schema == "lander":
        inputs.extend([cycle.get("id"), judge["verdicts"], judge["land"]["backups"], st["decisions"]])
    elif schema == "planner_turn":
        # Self-checks persist the current spec/plan draft before the planner returns.
        inputs.extend([st["goal"], st["discovery"]])
        if st["stage"] not in ("spec", "plan"):
            inputs.append(spec)
        if st["stage"] != "plan":
            inputs.append(plan)
    elif schema in {"scout", "prototyper"}:
        inputs.extend([st["goal"], st["discovery"], plan.get("compiled_digest"), subkey])
    elif schema == "baseline_verifier":
        inputs.extend([plan.get("compiled_digest"), plan.get("done_cases"), subkey])
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def recovery_error(attempt: dict[str, Any], detail: str) -> RunweldError:
    return RunweldError(
        "review-recovery-blocked" if attempt.get("role") == "reviewer" else "attempt-recovery-blocked",
        f"attempt {attempt['id']} ({attempt['subkey']}): {detail}",
        f"inspect the task worktree and attempt log at {attempt.get('log_path') or 'logs/'} before continuing",
    )


def attempt_assignment(attempt: dict[str, Any]) -> dict[str, Any]:
    try:
        meta = json.loads(attempt["assignment_json"])
    except (ValueError, KeyError):
        meta = {}
    if not isinstance(meta, dict) or meta.get("version") != 11:
        raise recovery_error(attempt, "the previous attempt has no recoverable assignment evidence")
    return meta


def check_result_revision(
    task_ref: TaskRef, attempt: dict[str, Any], output_head: str, *, registry: RunnerRegistry = DEFAULT_REGISTRY,
) -> None:
    st = load_state(task_ref)
    meta = attempt_assignment(attempt)
    if assignment_scope(task_ref, st, meta["schema"], meta["subkey"]) != meta["scope"]:
        raise recovery_error(attempt, "the assignment or its approved inputs changed")
    tree = task_worktree_path(task_ref, st)
    current_head = _check_result_head(tree, st["branch"], attempt, meta, output_head)
    if meta["schema"] == "reviewer" or attempt.get("role") == "reviewer":
        _check_review_target(st, tree, current_head, attempt, meta, registry)


def _check_review_target(
    st: dict[str, Any], tree: Path, head: str, attempt: dict[str, Any], meta: dict[str, Any], registry: RunnerRegistry,
) -> None:
    cycles = st["review"]["cycles"]
    if st["stage"] != "review" or not cycles or _open_fix(cycles[-1]):
        raise recovery_error(attempt, "the review assignment is no longer active")
    cycle = cycles[-1]
    assignment, commit_range, scope = _review_assignment(st, cycle, head, tree=tree)
    executor = resolve_role_executor(st["run"], "reviewer", reviewer_scope=scope)
    runner = registry.get(str(executor.get("provider") or ""))
    expected = {"assignment": assignment, "range": commit_range, "scope": scope, "executor": executor}
    if (
        meta.get("review") != expected or meta["schema"] != "reviewer" or attempt["role"] != "reviewer"
        or attempt["stage"] != "review" or meta["subkey"] != f"review-{assignment}" or meta["before_head"] != head
        or not re.fullmatch(rf"review-{re.escape(assignment)}(?:-repair-[1-9][0-9]*)?", attempt["subkey"])
        or runner is None or attempt.get("provider") != runner.name
        or any(attempt.get(key) != str(executor.get(key) or "") for key in ("model", "effort"))
    ):
        raise recovery_error(attempt, "the review assignment, range or executor changed")


def _check_result_head(
    tree: Path, branch: str, attempt: dict[str, Any], meta: dict[str, Any], output_head: str,
) -> str:
    require_on_branch(tree, branch)
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", output_head):
        raise recovery_error(attempt, "the worker did not record its resulting revision")
    current_head = head_sha(tree)
    if meta["schema"] == "implementer_phase":
        eligible = is_ancestor(tree, meta["before_head"], output_head) and is_ancestor(tree, output_head, current_head)
    else:
        eligible = current_head == output_head
        if meta["schema"] in _ASSESSED_SCHEMAS:
            eligible = eligible and meta["before_head"] == output_head
    if not eligible:
        raise recovery_error(attempt, f"expected revision {output_head[:12]}, found {current_head[:12]}")
    return current_head


def result_payload(
    task_ref: TaskRef, attempt: dict[str, Any], *, registry: RunnerRegistry = DEFAULT_REGISTRY,
) -> dict[str, Any]:
    check_result_revision(task_ref, attempt, attempt["result_head"], registry=registry)
    try:
        result = json.loads(attempt["result_json"])
    except ValueError:
        result = None
    if not isinstance(result, dict) or not result:
        raise recovery_error(attempt, "the previous attempt has no validated result")
    artifacts = result.get("_draft_artifacts")
    if artifacts is not None and (
        planner_artifacts(task_ref, attempt["stage"], result.get("action", "")) != artifacts
        or (result.get("artifact") and not Path(result["artifact"]).is_file())
    ):
        raise recovery_error(attempt, "the drafted artifacts changed after validation")
    return result


def run_commands(task_ref: TaskRef, commands: list[list[str]]) -> None:
    run_workflow_commands(task_ref, commands)


@contextmanager
def _application_transaction(task_ref: TaskRef, attempt_id: int):
    try:
        with db.transaction() as conn:
            yield conn
    except RunweldError as exc:
        with db.transaction() as conn:
            conn.execute(
                "UPDATE task_attempts SET error = ? WHERE task_pk = ? AND id = ? AND status = 'done' AND applied_at IS NULL",
                (exc.message, task_ref.pk, attempt_id),
            )
        raise


def apply_result(
    task_ref: TaskRef,
    attempt: dict[str, Any],
    commands: list[list[str]],
    *,
    mutate: Callable[[], None] | None = None,
    registry: RunnerRegistry = DEFAULT_REGISTRY,
) -> bool:
    with _application_transaction(task_ref, attempt["id"]) as conn:
        row = conn.execute(
            "SELECT * FROM task_attempts WHERE task_pk = ? AND id = ?", (task_ref.pk, attempt["id"]),
        ).fetchone()
        if row is None:
            raise recovery_error(attempt, "the saved result no longer exists")
        saved = dict(row)
        if saved["applied_at"]:
            return False
        if saved["status"] != "done":
            raise recovery_error(saved, f"cannot apply a {saved['status']} attempt")
        result = result_payload(task_ref, saved, registry=registry)
        run_commands(task_ref, commands)
        if mutate is not None:
            mutate()
        st = load_state(task_ref)
        tree = task_worktree_path(task_ref, st)
        meta = attempt_assignment(saved)
        output_head = saved["result_head"]
        current_head = _check_result_head(tree, st["branch"], saved, meta, output_head)
        if meta["schema"] == "implementer_phase" and result["status"] == "done":
            from runweld.workflow.build import unreported_phase_changes

            phase = next((p for p in st["plan"]["phases"] if f"phase-{p['n']}" == meta["subkey"]), None)
            if phase is None:
                raise recovery_error(saved, "the phase no longer exists")
            late = unreported_phase_changes(tree, st, phase, output_head, current_head, [])
            if late:
                sha, paths = next(iter(late.items()))
                raise recovery_error(
                    saved, f"commit {sha[:12]} touched {', '.join(paths)} after the worker recorded {output_head[:12]}",
                )
            # Phase close reads live HEAD before the final revision is captured.
            for sha in (phase.get("report") or {}).get("commits", []):
                if not is_ancestor(tree, sha, output_head):
                    raise recovery_error(saved, f"reported commit {sha[:12]} is outside worker revision {output_head[:12]}")
        conn.execute("UPDATE task_attempts SET applied_at = ?, error = '' WHERE id = ?", (utc_now(), saved["id"]))
    try:
        from runweld.engine.worker import cleanup_applied_worker

        cleanup_applied_worker(task_ref, saved["id"])
    except Exception:
        # The supervisor retries terminal cleanup after a committed application.
        pass
    return True
