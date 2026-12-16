"""Stage 1 (clarify & clarify bug) and Stage 2 (prototype) workflow operations (Layer 2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld.core.models import TaskRef
from runweld.core.schema import require_nonempty
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha, require_on_branch
from runweld.guides.loader import load_stage_guide
from runweld.state.store import mutate_state, task_worktree_path
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.guards import (
    has_open_questions,
    question_text,
    record_history,
    require_registered,
    require_stage,
    transition,
)


def _resolve_artifact(task_ref: TaskRef, raw_path: str) -> str:
    p = Path(raw_path)
    task_dir = task_ref.task_dir
    if not p.is_absolute():
        # Check relative to task_dir/artifacts, task_dir, cwd, worktree, or project checkout
        for base in (task_dir / "artifacts", task_dir, Path.cwd(), task_ref.worktree, task_ref.project.checkout):
            cand = (base / p).resolve()
            if cand.is_file():
                p = cand
                break
    if not p.is_file():
        raise RunweldError(
            "missing-artifact",
            f"artifact file {raw_path!r} does not exist",
            f"create the artifact file (e.g. under `{task_dir / 'artifacts'}`) and pass its path",
        )
    return str(p)


# ---------------------------------------------------------------------------
# Stage 1a: clarify {start|save|done|skip|guide} (feature branch)
# ---------------------------------------------------------------------------

def clarify_guide(_args: Any = None) -> WorkflowResult:
    guide_text = load_stage_guide("clarify")
    return WorkflowResult(
        data={"stage": "clarify", "guide": guide_text},
        raw_text=guide_text.removesuffix("\n"),
    )


def clarify_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if st["bug"]:
            raise RunweldError(
                "bug-task",
                f"task `{tid}` is a bug task — use `runweld clarify bug start {tid}`",
                f"run `runweld clarify bug start {tid}`",
            )
        bucket = st["discovery"]["clarify"]
        if bucket["status"] == "active":
            return WorkflowResult(data=bucket, lines=[f"Clarify already active for `{tid}`."])
        bucket["status"] = "active"
        record_history(st, "clarify.start", "interview started")
    return WorkflowResult(data=bucket, lines=[f"Started clarify for `{tid}`."])


def _normalize_options(raw_options: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for raw in raw_options or []:
        opt = require_nonempty(raw, "--option")
        if opt not in cleaned:
            cleaned.append(opt)
    return cleaned


def _archive_cleared_questions(
    bucket: dict[str, Any],
    *,
    answer: str | None,
    context: str | None = None,
    options: list[str] | None = None,
) -> None:
    """Preserve cleared questions (including structured context/options) and their settled answer in `bucket['qa']`."""
    prior = list(bucket.get("questions") or [])
    if prior:
        qa = bucket.setdefault("qa", [])
        settled = (answer or bucket.get("result") or "").strip()
        for item in prior:
            if not isinstance(item, (str, dict)):
                continue
            q_txt = question_text(item).strip()
            if not q_txt:
                continue
            entry: dict[str, Any] = {"question": q_txt, "answer": settled}
            item_ctx = (item.get("context") or "").strip() if isinstance(item, dict) and isinstance(item.get("context"), str) else ""
            item_opts = (
                [o.strip() for o in (item.get("options") or []) if isinstance(o, str) and o.strip()]
                if isinstance(item, dict)
                else []
            )
            eff_ctx = item_ctx or context
            eff_opts = item_opts or list(options or [])
            if eff_ctx:
                entry["context"] = eff_ctx
            if eff_opts:
                entry["options"] = eff_opts
            qa.append(entry)
    bucket["questions"] = []


def _apply_questions_and_answers(
    bucket: dict[str, Any],
    *,
    questions: list[str] | None,
    answer: str | None,
    clear_questions: bool,
    context: str | None = None,
    options: list[str] | None = None,
) -> None:
    """Apply open questions, settled Q&A pairs, or cleared-question archival to a discovery bucket."""
    opts = list(options or [])
    if clear_questions:
        _archive_cleared_questions(bucket, answer=answer, context=context, options=opts)
    if questions:
        for q in questions:
            q_clean = require_nonempty(q, "--question")
            if answer is not None:
                prior_ctx: str | None = None
                prior_opts: list[str] = []
                remaining: list[Any] = []
                for existing in bucket.get("questions") or []:
                    if question_text(existing).strip() == q_clean:
                        if isinstance(existing, dict):
                            if not prior_ctx and isinstance(existing.get("context"), str) and existing["context"].strip():
                                prior_ctx = existing["context"].strip()
                            if not prior_opts and isinstance(existing.get("options"), list):
                                prior_opts = [o.strip() for o in existing["options"] if isinstance(o, str) and o.strip()]
                    else:
                        remaining.append(existing)
                bucket["questions"] = remaining
                entry: dict[str, Any] = {"question": q_clean, "answer": answer}
                eff_ctx = context or prior_ctx
                eff_opts = opts or prior_opts
                if eff_ctx:
                    entry["context"] = eff_ctx
                if eff_opts:
                    entry["options"] = eff_opts
                qa = bucket.setdefault("qa", [])
                qa.append(entry)
            else:
                if context or opts:
                    new_item: Any = {"question": q_clean}
                    if context:
                        new_item["context"] = context
                    if opts:
                        new_item["options"] = list(opts)
                else:
                    new_item = q_clean
                existing_idx = next(
                    (idx for idx, ex in enumerate(bucket["questions"]) if question_text(ex).strip() == q_clean),
                    None,
                )
                if existing_idx is None:
                    bucket["questions"].append(new_item)
                elif isinstance(new_item, dict):
                    bucket["questions"][existing_idx] = new_item


def clarify_save(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if st["bug"]:
            raise RunweldError("bug-task", f"task `{tid}` is a bug task", f"use `runweld clarify bug save {tid}`")
        bucket = st["discovery"]["clarify"]
        if bucket["status"] != "active":
            raise RunweldError("not-started", "clarify has not been started yet", f"run `runweld clarify start {tid}` first")
        raw_result = getattr(args, "result", None)
        if raw_result is not None:
            bucket["result"] = require_nonempty(raw_result, "--result")
        answer = require_nonempty(args.answer, "--answer") if getattr(args, "answer", None) else None
        context = require_nonempty(args.context, "--context") if getattr(args, "context", None) else None
        options = _normalize_options(getattr(args, "option", None))
        _apply_questions_and_answers(
            bucket,
            questions=getattr(args, "question", None),
            answer=answer,
            clear_questions=bool(getattr(args, "clear_questions", False)),
            context=context,
            options=options,
        )
        record_history(st, "clarify.save", f"questions={len(bucket['questions'])}")
    return WorkflowResult(
        data=bucket,
        lines=[f"Saved clarify progress for `{tid}` (open questions: {len(bucket['questions'])})."],
    )


def clarify_done(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    result = require_nonempty(args.result, "--result")
    by = require_nonempty(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if st["bug"]:
            raise RunweldError("bug-task", f"task `{tid}` is a bug task", f"use `runweld clarify bug done {tid}`")
        bucket = st["discovery"]["clarify"]
        if bucket["status"] != "active":
            raise RunweldError("not-started", "clarify has not been started yet", f"run `runweld clarify start {tid}` first")
        # Never wipe open questions on `done`
        open_qs = has_open_questions(bucket)
        if open_qs:
            raise RunweldError(
                "open-questions",
                f"cannot complete clarify while {len(open_qs)} question(s) remain open: {open_qs[0]!r}",
                f"answer them with the human, then run `runweld clarify save {tid} --clear-questions --result \"...\"` before `clarify done`",
            )
        bucket["result"] = result
        bucket["approved_by"] = by
        bucket["approved_words"] = words
        bucket["status"] = "done"
        next_stage = "plan" if st["discovery"]["prototype"]["status"] == "skipped" else "prototype"
        transition(st, next_stage, action="clarify.done", detail=f"by {by}: {result}")
    return WorkflowResult(
        data={"id": tid, "stage": next_stage, "clarify": bucket},
        lines=[f"Clarify completed for `{tid}` by {by}. Next stage: `{next_stage}`."],
    )


def clarify_skip(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    by = require_nonempty(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    reason = require_nonempty(args.reason, "--reason") if getattr(args, "reason", None) else words
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if st["bug"]:
            raise RunweldError("cannot-skip-bug", "bug reproduction cannot be skipped", f"use `runweld clarify bug start {tid}`")
        bucket = st["discovery"]["clarify"]
        open_qs = has_open_questions(bucket)
        if open_qs:
            raise RunweldError("open-questions", "cannot skip clarify while open questions remain", "clear answered questions first")
        bucket["status"] = "skipped"
        bucket["reason"] = reason
        bucket["skipped_by"] = by
        bucket["skipped_words"] = words
        next_stage = "plan" if st["discovery"]["prototype"]["status"] == "skipped" else "prototype"
        transition(st, next_stage, action="clarify.skip", detail=f"by {by}: {reason}")
    return WorkflowResult(
        data={"id": tid, "stage": next_stage, "clarify": bucket},
        lines=[f"Clarify skipped for `{tid}` by {by}. Next stage: `{next_stage}`."],
    )


# ---------------------------------------------------------------------------
# Stage 1b: clarify bug {start|save|done|guide} (bug branch — NO skip!)
# ---------------------------------------------------------------------------

def clarify_bug_guide(_args: Any = None) -> WorkflowResult:
    guide_text = load_stage_guide("clarify-bug")
    return WorkflowResult(
        data={"stage": "clarify-bug", "guide": guide_text},
        raw_text=guide_text.removesuffix("\n"),
    )


def _require_bug_base(task_ref: TaskRef, st: dict[str, Any]) -> None:
    tree = task_worktree_path(task_ref, st)
    require_on_branch(tree, st["branch"])
    if head_sha(tree) != st["base"]:
        raise RunweldError(
            "not-on-base",
            f"bug reproduction must run on task base {st['base'][:12]}, current HEAD is {head_sha(tree)[:12]}",
            "reproduce the bug on base commit before making fix commits",
        )


def clarify_bug_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if not st["bug"]:
            raise RunweldError("not-bug-task", f"task `{tid}` is not a bug task", f"use `runweld clarify start {tid}`")
        _require_bug_base(task_ref, st)
        bucket = st["discovery"]["bug"]
        if bucket["status"] == "active":
            return WorkflowResult(data=bucket, lines=[f"Bug reproduction already active for `{tid}`."])
        bucket["status"] = "active"
        record_history(st, "clarify.bug.start", "reproduction started")
    return WorkflowResult(data=bucket, lines=[f"Started bug reproduction for `{tid}`."])


def clarify_bug_save(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if not st["bug"]:
            raise RunweldError("not-bug-task", f"task `{tid}` is not a bug task", f"use `runweld clarify save {tid}`")
        _require_bug_base(task_ref, st)
        bucket = st["discovery"]["bug"]
        if bucket["status"] != "active":
            raise RunweldError("not-started", "bug reproduction has not been started", f"run `runweld clarify bug start {tid}` first")
        raw_result = getattr(args, "result", None)
        if raw_result is not None:
            bucket["result"] = require_nonempty(raw_result, "--result")
        answer = require_nonempty(args.answer, "--answer") if getattr(args, "answer", None) else None
        context = require_nonempty(args.context, "--context") if getattr(args, "context", None) else None
        options = _normalize_options(getattr(args, "option", None))
        _apply_questions_and_answers(
            bucket,
            questions=getattr(args, "question", None),
            answer=answer,
            clear_questions=bool(getattr(args, "clear_questions", False)),
            context=context,
            options=options,
        )
        record_history(st, "clarify.bug.save", f"questions={len(bucket['questions'])}")
    return WorkflowResult(data=bucket, lines=[f"Saved bug investigation for `{tid}`."])


def clarify_bug_done(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    result = require_nonempty(args.result, "--result")
    command = require_nonempty(args.command, "--command")
    artifact = _resolve_artifact(task_ref, require_nonempty(args.artifact, "--artifact"))
    by = require_nonempty(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify")
        if not st["bug"]:
            raise RunweldError("not-bug-task", f"task `{tid}` is not a bug task", f"use `runweld clarify done {tid}`")
        _require_bug_base(task_ref, st)
        bucket = st["discovery"]["bug"]
        if bucket["status"] != "active":
            raise RunweldError("not-started", "bug reproduction has not been started", f"run `runweld clarify bug start {tid}` first")
        open_qs = has_open_questions(bucket)
        if open_qs:
            raise RunweldError("open-questions", f"{len(open_qs)} open question(s) remain", "resolve and clear questions before completing")
        bucket["result"] = result
        bucket["command"] = command
        bucket["artifact"] = artifact
        bucket["approved_by"] = by
        bucket["approved_words"] = words
        bucket["status"] = "done"
        # Converges directly into `plan` (Iron Gate #1 validates & approves spec.md + plan.md together)
        transition(st, "plan", action="clarify.bug.done", detail=f"by {by}: {result}")
    return WorkflowResult(
        data={"id": tid, "stage": "plan", "bug": bucket},
        lines=[f"Bug reproduction confirmed for `{tid}` by {by}. Next stage: `plan`."],
    )


# ---------------------------------------------------------------------------
# Stage 2: prototype {start|save|done|skip|guide}
# ---------------------------------------------------------------------------

def prototype_guide(_args: Any = None) -> WorkflowResult:
    guide_text = load_stage_guide("prototype")
    return WorkflowResult(
        data={"stage": "prototype", "guide": guide_text},
        raw_text=guide_text.removesuffix("\n"),
    )


def prototype_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "prototype")
        bucket = st["discovery"]["prototype"]
        if bucket["status"] == "active":
            return WorkflowResult(data=bucket, lines=[f"Prototype already active for `{tid}`."])
        bucket["status"] = "active"
        record_history(st, "prototype.start", "prototype started")
    return WorkflowResult(data=bucket, lines=[f"Started prototype for `{tid}`."])


def prototype_save(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "prototype")
        bucket = st["discovery"]["prototype"]
        if bucket["status"] != "active":
            raise RunweldError("not-started", "prototype has not been started", f"run `runweld prototype start {tid}` first")
        raw_result = getattr(args, "result", None)
        if raw_result is not None:
            bucket["result"] = require_nonempty(raw_result, "--result")
        raw_artifact = getattr(args, "artifact", None)
        if raw_artifact is not None:
            bucket["artifact"] = _resolve_artifact(task_ref, raw_artifact)
        answer = require_nonempty(args.answer, "--answer") if getattr(args, "answer", None) else None
        context = require_nonempty(args.context, "--context") if getattr(args, "context", None) else None
        options = _normalize_options(getattr(args, "option", None))
        _apply_questions_and_answers(
            bucket,
            questions=getattr(args, "question", None),
            answer=answer,
            clear_questions=bool(getattr(args, "clear_questions", False)),
            context=context,
            options=options,
        )
        record_history(st, "prototype.save", f"questions={len(bucket['questions'])}")
    return WorkflowResult(data=bucket, lines=[f"Saved prototype progress for `{tid}`."])


def prototype_done(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    result = require_nonempty(args.result, "--result")
    by = require_nonempty(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    with mutate_state(task_ref) as st:
        require_stage(st, "prototype")
        bucket = st["discovery"]["prototype"]
        if bucket["status"] != "active":
            raise RunweldError("not-started", "prototype has not been started", f"run `runweld prototype start {tid}` first")
        open_qs = has_open_questions(bucket)
        if open_qs:
            raise RunweldError("open-questions", f"{len(open_qs)} open question(s) remain", "resolve and clear questions before completing")
        artifact = bucket.get("artifact")
        raw_artifact = getattr(args, "artifact", None)
        if raw_artifact:
            artifact = _resolve_artifact(task_ref, raw_artifact)
        # A completed prototype must reference an existing artifact
        if not artifact:
            raise RunweldError(
                "missing-artifact",
                "completing a prototype requires an existing `--artifact PATH` (or saved artifact)",
                f"pass `--artifact <path>` pointing to the prototype file or use `runweld prototype skip {tid} --by \"<Human>\" --words \"...\"`",
            )
        bucket["result"] = result
        bucket["artifact"] = artifact
        bucket["approved_by"] = by
        bucket["approved_words"] = words
        bucket["status"] = "done"
        transition(st, "plan", action="prototype.done", detail=f"by {by}: {result}")
    return WorkflowResult(
        data={"id": tid, "stage": "plan", "prototype": bucket},
        lines=[f"Prototype completed for `{tid}` by {by}. Next stage: `plan`."],
    )


def prototype_skip(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    by = require_nonempty(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    reason = require_nonempty(args.reason, "--reason") if getattr(args, "reason", None) else words
    with mutate_state(task_ref) as st:
        require_stage(st, "prototype")
        bucket = st["discovery"]["prototype"]
        if has_open_questions(bucket):
            raise RunweldError("open-questions", "cannot skip prototype while open questions remain", "clear answered questions first")
        bucket["status"] = "skipped"
        bucket["reason"] = reason
        bucket["skipped_by"] = by
        bucket["skipped_words"] = words
        transition(st, "plan", action="prototype.skip", detail=f"by {by}: {reason}")
    return WorkflowResult(
        data={"id": tid, "stage": "plan", "prototype": bucket},
        lines=[f"Prototype skipped for `{tid}` by {by}. Next stage: `plan`."],
    )
