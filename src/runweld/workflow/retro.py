"""Stage 8 retrospective analysis and owner-gated lesson capture (`finish retro` — Layer 2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.retro import (
    analyze_task_retro,
    extract_existing_lesson_keys,
    format_lesson_entry,
    lesson_dedupe_key,
    lesson_rule_key,
    parse_apply_selection,
)
from runweld.errors import RunweldError
from runweld.factory.config import read_factory_inbox_secret
from runweld.state.store import load_state
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.final_report import task_forbidden_roots
from runweld.workflow.guards import require_registered
from runweld.workflow.review import verify_secret_values

_LESSONS_HEADER = "# Lessons\n\nInstitutional lessons recorded for coding agents.\n\n"
_DURABLE_RETRO_DOCS = ("report.md", "notes.md", "judge.md", "plan.md")


def _read_optional_task_docs(task_dir: Path) -> dict[str, str]:
    docs: dict[str, str] = {}
    for name in _DURABLE_RETRO_DOCS:
        path = task_dir / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if text.strip():
            docs[name] = text
    return docs


def _collect_task_secrets(task_ref: TaskRef) -> tuple[str, ...]:
    vals: list[str] = []
    try:
        vals.extend(verify_secret_values(task_ref))
    except RunweldError:
        pass
    try:
        inbox_secret = read_factory_inbox_secret(task_ref.project.factory)
        if inbox_secret:
            vals.append(inbox_secret)
    except RunweldError:
        pass
    return tuple(dict.fromkeys(v for v in vals if isinstance(v, str) and v.strip()))


def _read_existing_markdown(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def finish_retro(args: Any) -> WorkflowResult:
    """Analyze a finished task and preview or explicitly apply owner-selected lessons."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    st = load_state(task_ref)

    status = str(st.get("status") or "active")
    if status not in ("merged", "completed", "cancelled"):
        raise RunweldError(
            "task-not-finished",
            f"task `{tid}` is still `{status}` (stage `{st.get('stage')}`)",
            f"finish or close `{tid}` before running `runweld finish retro {tid}`",
        )

    docs = _read_optional_task_docs(task_ref.task_dir)
    secrets = _collect_task_secrets(task_ref)
    forbidden_roots = tuple(task_forbidden_roots(task_ref, st))
    analysis = analyze_task_retro(
        task_id=tid,
        project_slug=task_ref.project.slug,
        state=st,
        task_docs=docs,
        secrets=secrets,
        forbidden_roots=forbidden_roots,
    )

    project_lessons_path = task_ref.project.lessons_path
    shared_lessons_path = task_ref.project.factory.shared_lessons_path
    target_paths: dict[str, Path] = {
        "project": project_lessons_path,
        "shared": shared_lessons_path,
    }
    existing_keys_by_scope: dict[str, set[str]] = {
        scope: extract_existing_lesson_keys(_read_existing_markdown(path))
        for scope, path in target_paths.items()
    }

    candidates: list[dict[str, Any]] = []
    for raw_item in analysis["candidates"]:
        scope = str(raw_item["scope"])
        target_path = target_paths[scope]
        rkey = lesson_rule_key(str(raw_item["rule"]))
        already = bool(rkey and rkey in existing_keys_by_scope[scope])
        candidates.append(
            {
                **raw_item,
                "target": str(target_path),
                "already_recorded": already,
            }
        )

    raw_apply = getattr(args, "apply", None)
    mode = "apply" if raw_apply is not None else "preview"
    applied: list[dict[str, Any]] = []
    skipped_duplicates: list[dict[str, Any]] = []

    if not candidates:
        payload: dict[str, Any] = {
            "id": tid,
            "project": task_ref.project.key,
            "mode": mode,
            "recommendation": analysis["recommendation"],
            "targets": {
                "project": str(project_lessons_path),
                "shared": str(shared_lessons_path),
            },
            "sources_analyzed": analysis["sources_analyzed"],
            "candidates": [],
            "excluded": analysis["excluded"],
            "applied": [],
            "skipped_duplicates": [],
        }
        return WorkflowResult(
            data=payload,
            lines=[f"No actionable lessons to propose for `{tid}`."],
        )

    if mode == "apply":
        selected = parse_apply_selection(str(raw_apply), candidates)
        content_cache: dict[str, str] = {}
        keys_cache: dict[str, set[str]] = {
            scope: set(keys) for scope, keys in existing_keys_by_scope.items()
        }
        dirty_scopes: set[str] = set()

        for item in selected:
            scope = str(item["scope"])
            target_path = target_paths[scope]
            entry = format_lesson_entry(item, task_id=tid)
            rkey = lesson_rule_key(str(item["rule"]))
            fkey = lesson_dedupe_key(entry)
            known = keys_cache[scope]
            if (rkey and rkey in known) or (fkey and fkey in known):
                skipped_duplicates.append(
                    {
                        "id": item["id"],
                        "scope": scope,
                        "target": str(target_path),
                        "rule": item["rule"],
                    }
                )
                continue

            if scope not in content_cache:
                existing_text = _read_existing_markdown(target_path)
                content_cache[scope] = existing_text if existing_text else _LESSONS_HEADER
            current = content_cache[scope]
            sep = "" if (not current or current.endswith("\n")) else "\n"
            content_cache[scope] = current + sep + entry
            dirty_scopes.add(scope)
            if rkey:
                known.add(rkey)
            if fkey:
                known.add(fkey)
            item["already_recorded"] = True
            applied.append(
                {
                    "id": item["id"],
                    "scope": scope,
                    "target": str(target_path),
                    "rule": item["rule"],
                    "entry": entry.rstrip("\n"),
                }
            )

        for scope in ("project", "shared"):
            if scope in dirty_scopes:
                atomic_write_text(target_paths[scope], content_cache[scope])

    lines: list[str] = []
    if mode == "preview":
        lines.append(f"Retro preview for `{tid}` ({len(candidates)} candidate lesson(s)):")
        for idx, item in enumerate(candidates, start=1):
            dup_tag = " [already recorded]" if item["already_recorded"] else ""
            lines.append(f"  {idx}. [{item['id']}] ({item['scope']} -> {item['target']}){dup_tag}")
            lines.append(f"     Rule: {item['rule']}")
            lines.append(f"     Example: {item['example']}")
            lines.append(f"     Why missed: {item['why_missed']}")
            lines.append(f"     Prevention: {item['prevention']}")
        wishes = analysis["excluded"]["new_wishes"]
        exceptions = analysis["excluded"]["accepted_exceptions"]
        if wishes or exceptions:
            lines.append(
                f"Excluded: {len(wishes)} new wish(es), {len(exceptions)} consciously accepted exception(s)."
            )
        lines.append(
            f"Preview only — no files modified. To apply, run: `runweld finish retro {tid} --apply all` (or `--apply 1,2`)."
        )
    else:
        if applied:
            lines.append(f"Applied {len(applied)} lesson(s) for `{tid}`:")
            for item in applied:
                lines.append(f"  - [{item['id']}] ({item['scope']} -> {item['target']}): {item['rule']}")
        if skipped_duplicates:
            lines.append(f"Skipped {len(skipped_duplicates)} duplicate lesson(s) already present:")
            for item in skipped_duplicates:
                lines.append(f"  - [{item['id']}] ({item['scope']} -> {item['target']}): {item['rule']}")
        if not applied and not skipped_duplicates:
            lines.append(f"No lessons applied for `{tid}`.")

    payload = {
        "id": tid,
        "project": task_ref.project.key,
        "mode": mode,
        "recommendation": analysis["recommendation"],
        "targets": {
            "project": str(project_lessons_path),
            "shared": str(shared_lessons_path),
        },
        "sources_analyzed": analysis["sources_analyzed"],
        "candidates": candidates,
        "excluded": analysis["excluded"],
        "applied": applied,
        "skipped_duplicates": skipped_duplicates,
    }
    return WorkflowResult(data=payload, lines=lines)
