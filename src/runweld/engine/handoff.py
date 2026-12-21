"""Deterministic durable handoff rendering and shared formatting helpers for engine orchestration."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from runweld.core.io import atomic_write_text, sha256_text
from runweld.core.machine import question_text, record_history
from runweld.core.models import TaskRef
from runweld.core.schema import utc_now
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.build import project_knowledge_lines


def _fmt_exec(ec: dict[str, Any]) -> str:
    parts = [str(ec.get("provider") or ""), str(ec.get("model") or "")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " / ".join(p for p in parts if p)


def _knowledge_block(project_knowledge: dict[str, Any]) -> str:
    return "\n".join(project_knowledge_lines(project_knowledge))


_SANDBOX_LINK_RE = re.compile(r"\]\(\s*sandbox:(/+)")


def _sanitize_guide_markdown(text: str) -> str:
    """Strip Codex-style `sandbox:/...` URL prefixes from Markdown file links."""
    return _SANDBOX_LINK_RE.sub(r"](\1", text)


def _normalize_planner_session(st: dict[str, Any]) -> dict[str, Any]:
    raw = st.get("planner_session")
    if not isinstance(raw, dict):
        return {
            "stage": None,
            "session_id": "",
            "handoff_cursor_msg_id": 0,
            "handoff_count": 0,
            "reset_count": 0,
            "last_message_request_id": "",
            "last_completed_request_id": "",
            "queued_messages": [],
        }
    return {
        "stage": raw.get("stage"),
        "session_id": str(raw.get("session_id") or ""),
        "handoff_cursor_msg_id": int(raw.get("handoff_cursor_msg_id") or 0),
        "handoff_count": int(raw.get("handoff_count") or 0),
        "reset_count": int(raw.get("reset_count") or 0),
        "last_message_request_id": str(raw.get("last_message_request_id") or ""),
        "last_completed_request_id": str(raw.get("last_completed_request_id") or ""),
        "queued_messages": list(raw.get("queued_messages") or []),
    }


def _format_bucket_lines(title: str, bucket: dict[str, Any], *, include_bug_fields: bool = False) -> list[str]:
    status = str(bucket.get("status") or "pending")
    result = (bucket.get("result") or "").strip()
    reason = (bucket.get("reason") or "").strip()
    command = (bucket.get("command") or "").strip() if include_bug_fields else ""
    artifact = (bucket.get("artifact") or "").strip()
    qa = [item for item in (bucket.get("qa") or []) if isinstance(item, dict) and (item.get("question") or item.get("answer"))]
    open_qs = [q for q in (bucket.get("questions") or []) if isinstance(q, (str, dict)) and question_text(q).strip()]
    approved_by = (bucket.get("approved_by") or "").strip()
    approved_words = (bucket.get("approved_words") or "").strip()
    skipped_by = (bucket.get("skipped_by") or "").strip()
    skipped_words = (bucket.get("skipped_words") or "").strip()

    lines: list[str] = [f"## {title} ({status})"]
    if result:
        lines.append(f"- **Settled result:** {result}")
    if reason and status == "skipped":
        lines.append(f"- **Skip reason:** {reason}")
    if command:
        lines.append(f"- **Repro command:** `{command}`")
    if artifact:
        lines.append(f"- **Artifact:** `{artifact}`")
    if approved_by:
        lines.append(f"- **Confirmed by:** {approved_by}" + (f' ("{approved_words}")' if approved_words else ""))
    elif skipped_by:
        lines.append(f"- **Skipped by:** {skipped_by}" + (f' ("{skipped_words}")' if skipped_words else ""))
    if qa:
        lines.append("- **Recorded Q&A:**")
        for item in qa:
            q_txt = str(item.get("question") or "").strip()
            a_txt = str(item.get("answer") or "").strip()
            ctx_txt = str(item.get("context") or "").strip()
            opts = [str(o).strip() for o in (item.get("options") or []) if isinstance(o, str) and o.strip()]
            lines.append(f"  - Q: {q_txt}")
            if ctx_txt:
                lines.append(f"    Context: {ctx_txt}")
            if opts:
                lines.append(f"    Options: {' | '.join(opts)}")
            if a_txt:
                lines.append(f"    A: {a_txt}")
    if open_qs:
        lines.append("- **Open questions:**")
        for q_item in open_qs:
            q_txt = question_text(q_item).strip()
            lines.append(f"  - {q_txt}")
            if isinstance(q_item, dict):
                ctx_txt = str(q_item.get("context") or "").strip()
                opts = [str(o).strip() for o in (q_item.get("options") or []) if isinstance(o, str) and o.strip()]
                if ctx_txt:
                    lines.append(f"    Context: {ctx_txt}")
                if opts:
                    lines.append(f"    Options: {' | '.join(opts)}")
    return lines


def _format_durable_discovery_context(st: dict[str, Any]) -> str:
    """Format durable discovery Q&A/results, decisions, and notes from `state.json` for spec/plan prompts."""
    sections: list[str] = []
    discovery = st.get("discovery") or {}
    if st.get("bug"):
        bug = discovery.get("bug") or {}
        if bug.get("status") != "pending" or bug.get("result") or bug.get("qa") or bug.get("questions") or bug.get("command") or bug.get("artifact"):
            sections.append("\n".join(_format_bucket_lines("Bug Reproduction", bug, include_bug_fields=True)))
    else:
        clarify = discovery.get("clarify") or {}
        if clarify.get("status") != "pending" or clarify.get("result") or clarify.get("qa") or clarify.get("questions") or clarify.get("reason"):
            sections.append("\n".join(_format_bucket_lines("Clarify", clarify)))

    proto = discovery.get("prototype") or {}
    if proto.get("status") not in ("pending", "not-applicable") or proto.get("result") or proto.get("qa") or proto.get("questions") or proto.get("artifact") or proto.get("reason"):
        sections.append("\n".join(_format_bucket_lines("Prototype", proto)))

    plan = st.get("plan") or {}
    if plan.get("qa") or plan.get("questions"):
        sections.append("\n".join(_format_bucket_lines("Plan Discussion", plan)))

    imported = plan.get("imported")
    if isinstance(imported, dict) and imported.get("plan_file"):
        imp_lines = [
            "## Imported External Plan",
            f"- **Source file:** `{imported.get('source_name') or Path(str(imported['plan_file'])).name}`",
            f"- **Staged path:** `{imported['plan_file']}`",
            f"- **Runweld format compliant:** {'yes (keep as-is if accurate to repo)' if imported.get('format_compliant') else 'no (adapt into Runweld plan.md format)'}",
            f"- **Status:** {'processed' if imported.get('processed') else 'awaiting Planner review, adaptation, and summary'}",
        ]
        if imported.get("spec_file"):
            imp_lines.append(f"- **Staged spec:** `{imported['spec_file']}`")
        if imported.get("summary_file"):
            imp_lines.append(f"- **Staged summary:** `{imported['summary_file']}`")
        imp_path = Path(str(imported["plan_file"]))
        if not imported.get("processed") and imp_path.is_file():
            try:
                imp_text = imp_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                imp_text = ""
            if imp_text:
                if len(imp_text) > 6000:
                    imp_text = imp_text[:6000].rstrip() + "\n...(truncated; read the staged file directly)"
                imp_lines.extend(["", "```markdown", imp_text, "```"])
        sections.append("\n".join(imp_lines))

    decisions = [d for d in (st.get("decisions") or []) if isinstance(d, dict)]
    if decisions:
        d_lines = ["## Decisions"]
        for d in decisions:
            did = d.get("id") or "-"
            by = d.get("by") or "agent"
            phase_tag = f" P{d['phase']}" if d.get("phase") is not None else ""
            words_txt = (d.get("words") or "").strip()
            words_tag = f' [human: "{words_txt}"]' if words_txt else ""
            d_lines.append(f"- `{did}` ({by}{phase_tag}): {d.get('question', '')} -> {d.get('answer', '')}{words_tag}")
            ctx_txt = (d.get("context") or "").strip()
            if ctx_txt:
                d_lines.append(f"  - context: {ctx_txt}")
            why = (d.get("why") or "").strip()
            cost = (d.get("cost") or "").strip()
            if why or cost:
                d_lines.append(f"  - why: {why or '-'}; cost: {cost or '-'}")
        sections.append("\n".join(d_lines))

    notes = [n for n in (st.get("notes") or []) if isinstance(n, dict)]
    if notes:
        n_lines = ["## Human Notes"]
        for n in notes:
            num = n.get("n") or "?"
            status = n.get("status") or "open"
            cause = n.get("cause") or ""
            author = n.get("author") or "human"
            src = f" source={n['source']}" if n.get("source") else ""
            n_lines.append(f"- Note #{num} [{status}/{cause}] ({author}{src}): {n.get('text', '')}")
        sections.append("\n".join(n_lines))

    if not sections:
        return ""
    return "## Durable task context (from state.json)\n\n" + "\n\n".join(sections)


def is_state_synthesized_handoff(task_ref: TaskRef, st: dict[str, Any], handoff_text: str) -> bool:
    """Return True when `<task>/handoff.md` is an unmodified deterministic render of `state.json`."""
    if not handoff_text or not handoff_text.strip():
        return False
    ho = st.get("handoff") if isinstance(st.get("handoff"), dict) else {}
    custom = ho.get("custom")
    if custom is True:
        return False
    if custom is False:
        digest = ho.get("digest")
        if not digest:
            return True
        return sha256_text(handoff_text.rstrip() + "\n") == str(digest)
    return (
        int(ho.get("count") or 0) > 0
        and handoff_text.startswith(f"# Handoff — {task_ref.task_id} ({task_ref.project.key})")
        and "\n## Spec & Plan Status\n" in handoff_text
    )


def render_durable_handoff_markdown(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    extra_summary: str | None = None,
    from_stage: str | None = None,
) -> tuple[str, str]:
    """Deterministically build `<task>/handoff.md` and a concise summary directly from durable `state.json`."""
    stage = str(st.get("stage") or "clarify")
    summary_stage = from_stage or stage
    goal = str(st.get("goal") or "").strip()
    tdir = task_ref.task_dir
    discovery = st.get("discovery") or {}
    clarify = discovery.get("clarify") or {}
    bug = discovery.get("bug") or {}
    proto = discovery.get("prototype") or {}
    sp = st.get("spec") or {}
    pl = st.get("plan") or {}

    blocks: list[str] = [
        "\n".join(
            [
                f"# Handoff — {task_ref.task_id} ({task_ref.project.key})",
                "",
                f"- **Goal:** {goal}",
                f"- **Stage:** `{stage}` (status: `{st.get('status') or 'active'}`, type: `{'bug' if st.get('bug') else 'feature'}`)",
                f"- **Branch:** `{st.get('branch') or ''}` (base `{(st.get('base') or '')[:12]}`)",
                f"- **Worktree:** `{task_worktree_path(task_ref, st)}`",
            ]
        )
    ]

    clean_extra = (extra_summary or "").strip()
    if clean_extra:
        blocks.append(f"## Summary\n\n{clean_extra}")

    if st.get("bug"):
        blocks.append("\n".join(_format_bucket_lines("Bug Reproduction", bug, include_bug_fields=True)))
    else:
        blocks.append("\n".join(_format_bucket_lines("Clarify", clarify)))

    if (
        proto.get("status") not in ("pending", "not-applicable")
        or proto.get("result")
        or proto.get("artifact")
        or proto.get("qa")
        or proto.get("questions")
        or proto.get("reason")
    ):
        blocks.append("\n".join(_format_bucket_lines("Prototype", proto)))

    decisions = [d for d in (st.get("decisions") or []) if isinstance(d, dict)]
    if decisions:
        d_lines = ["## Decisions"]
        for d in decisions:
            did = d.get("id") or "-"
            by = d.get("by") or "agent"
            phase_tag = f" P{d['phase']}" if d.get("phase") is not None else ""
            words_txt = (d.get("words") or "").strip()
            words_tag = f' [human: "{words_txt}"]' if words_txt else ""
            d_lines.append(f"- `{did}` ({by}{phase_tag}): {d.get('question', '')} -> {d.get('answer', '')}{words_tag}")
            ctx_txt = (d.get("context") or "").strip()
            if ctx_txt:
                d_lines.append(f"  - context: {ctx_txt}")
            why = (d.get("why") or "").strip()
            cost = (d.get("cost") or "").strip()
            if why or cost:
                d_lines.append(f"  - why: {why or '-'}; cost: {cost or '-'}")
        blocks.append("\n".join(d_lines))

    notes = [n for n in (st.get("notes") or []) if isinstance(n, dict)]
    if notes:
        n_lines = ["## Human Notes"]
        for n in notes:
            num = n.get("n") or "?"
            status = n.get("status") or "open"
            cause = n.get("cause") or ""
            author = n.get("author") or "human"
            src = f" source={n['source']}" if n.get("source") else ""
            n_lines.append(f"- Note #{num} [{status}/{cause}] ({author}{src}): {n.get('text', '')}")
        blocks.append("\n".join(n_lines))

    sp_lines = ["## Spec & Plan Status"]
    spec_desc = f"status=`{sp.get('status') or 'pending'}`"
    if sp.get("none"):
        spec_desc += f", none ({sp.get('none_reason') or 'no product rules change'})"
    if (tdir / "spec.md").is_file():
        spec_desc += ", `spec.md` present"
    if isinstance(sp.get("approved"), dict) and sp["approved"].get("by"):
        spec_desc += f", approved by {sp['approved']['by']}"
    sp_lines.append(f"- **Spec:** {spec_desc}")

    plan_desc = f"status=`{pl.get('status') or 'pending'}`"
    if pl.get("title"):
        plan_desc += f", title={pl['title']!r}"
    if pl.get("ready_for_approval") is False and not pl.get("approved"):
        plan_desc += ", ready_for_approval=false"
    if (tdir / "plan.md").is_file():
        plan_desc += ", `plan.md` present"
    if (tdir / "summary.md").is_file():
        plan_desc += ", `summary.md` present"
    phases = pl.get("phases") or []
    if phases:
        done_cnt = sum(1 for ph in phases if ph.get("status") == "done")
        plan_desc += f", phases={done_cnt}/{len(phases)} done"
    sp_lines.append(f"- **Plan:** {plan_desc}")
    imported = pl.get("imported")
    if isinstance(imported, dict) and imported.get("plan_file"):
        sp_lines.append(
            f"- **Imported external plan:** `{imported['plan_file']}` "
            f"(processed={'yes' if imported.get('processed') else 'no'})"
        )
    for ph in phases:
        sp_lines.append(f"  - P{ph.get('n', '?')} [{ph.get('status', 'waiting')}]: {ph.get('title', '')}")
    blocks.append("\n".join(sp_lines))
    if pl.get("qa") or pl.get("questions"):
        blocks.append("\n".join(_format_bucket_lines("Plan Discussion", pl)))

    summary = clean_extra
    if not summary:
        if summary_stage == "clarify":
            summary = ((bug.get("result") if st.get("bug") else clarify.get("result")) or "").strip()
        elif summary_stage == "prototype":
            summary = (proto.get("result") or "").strip()
        elif summary_stage == "spec" and sp.get("none"):
            summary = (sp.get("none_reason") or "No lasting product rules change").strip()
    if not summary:
        settled = (
            (proto.get("result") or "").strip()
            or ((bug.get("result") if st.get("bug") else clarify.get("result")) or "").strip()
        )
        if settled:
            summary = settled[:180]
        else:
            summary = f"Handoff from {summary_stage}: {goal[:140]}" if goal else f"Handoff from {summary_stage}"

    markdown = "\n\n".join(blocks).rstrip() + "\n"
    return markdown, summary[:240]


def write_durable_handoff(
    task_ref: TaskRef,
    *,
    custom_markdown: str | None = None,
    extra_summary: str | None = None,
    from_stage: str | None = None,
    to_stage: str | None = None,
    reason: str = "manual",
) -> dict[str, Any]:
    """Atomically write `<task>/handoff.md` and record durable handoff metadata in SQLite state."""
    st = load_state(task_ref)
    cur_stage = str(st.get("stage") or "clarify")
    origin_stage = from_stage or cur_stage
    target_stage = to_stage or cur_stage
    clean_extra = (extra_summary or "").strip()

    if custom_markdown is not None:
        md_text = custom_markdown.rstrip() + "\n"
        summary = clean_extra
        if not summary:
            for raw_line in custom_markdown.splitlines():
                cleaned = raw_line.strip().lstrip("#").lstrip("-*").strip()
                if cleaned:
                    summary = cleaned[:240]
                    break
        if not summary:
            summary = f"Handoff from {origin_stage}"
    else:
        md_text, summary = render_durable_handoff_markdown(
            task_ref, st, extra_summary=extra_summary, from_stage=origin_stage,
        )

    handoff_path = task_ref.task_dir / "handoff.md"
    atomic_write_text(handoff_path, md_text)

    with mutate_state(task_ref) as mst:
        prev_ho = int((mst.get("handoff") or {}).get("count") or 0)
        prev_ps = int((mst.get("planner_session") or {}).get("handoff_count") or 0)
        count = max(prev_ho, prev_ps) + 1
        ho_meta: dict[str, Any] = {
            "count": count,
            "at": utc_now(),
            "from_stage": origin_stage,
            "to_stage": target_stage,
            "summary": summary,
            "custom": custom_markdown is not None,
            "digest": sha256_text(md_text),
        }
        if clean_extra:
            ho_meta["extra_summary"] = clean_extra
        mst["handoff"] = ho_meta
        cur_ps = _normalize_planner_session(mst)
        cur_ps["stage"] = target_stage
        cur_ps["session_id"] = ""
        cur_ps["handoff_count"] = count
        mst["planner_session"] = cur_ps
        detail = f"{origin_stage} -> {target_stage}" if target_stage != origin_stage else origin_stage
        record_history(mst, "handoff", f"{detail} ({reason}): {summary[:100]}")

    return {
        "ok": True,
        "task_uid": task_ref.full_id,
        "task_id": task_ref.task_id,
        "from_stage": origin_stage,
        "to_stage": target_stage,
        "handoff_count": count,
        "path": str(handoff_path),
        "summary": summary,
    }


synthesize_deterministic_handoff = write_durable_handoff
