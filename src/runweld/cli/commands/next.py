"""CLI command and output formatting for `runweld next`."""

from __future__ import annotations

import json
from typing import Any

from runweld.core.machine import question_text
from runweld.core.schema import format_tier_assignment
from runweld.engine.next_router import build_next_payload
from runweld.engine.status import queue_lines
from runweld.workflow.spec_plan import executor_selection_lines


def _print_durable_context(ctx: dict[str, Any]) -> None:
    parts: list[str] = []
    if ctx.get("handoff_md"):
        parts.append(f"[handoff.md: {ctx.get('handoff_path')}]\n{str(ctx['handoff_md']).rstrip()}")
    discovery = ctx.get("discovery") if isinstance(ctx.get("discovery"), dict) else {}
    for key, label in (("clarify", "Clarify"), ("bug", "Bug"), ("prototype", "Prototype")):
        bucket = discovery.get(key)
        if not isinstance(bucket, dict):
            continue
        qa = [item for item in (bucket.get("qa") or []) if isinstance(item, dict) and (item.get("question") or item.get("answer"))]
        raw_open_qs = [q for q in (bucket.get("questions") or []) if isinstance(q, (str, dict)) and question_text(q).strip()]
        result = (bucket.get("result") or "").strip()
        cmd = (bucket.get("command") or "").strip()
        art = (bucket.get("artifact") or "").strip()
        if not (qa or raw_open_qs or result or cmd or art):
            continue
        lines = [f"[{label} ({bucket.get('status') or 'pending'})]"]
        if result:
            lines.append(f"  Result: {result}")
        if cmd:
            lines.append(f"  Command: {cmd}")
        if art:
            lines.append(f"  Artifact: {art}")
        for item in qa:
            if item.get("context"):
                lines.append(f"  Context: {item['context']}")
            lines.append(f"  Q: {item.get('question', '')}")
            if item.get("options"):
                lines.append(f"  Options: {' | '.join(str(o) for o in item['options'])}")
            if item.get("answer"):
                lines.append(f"  A: {item.get('answer', '')}")
        for q in raw_open_qs:
            if isinstance(q, dict):
                if q.get("context"):
                    lines.append(f"  Context: {q['context']}")
                lines.append(f"  Open Q: {question_text(q).strip()}")
                if q.get("options"):
                    lines.append(f"  Options: {' | '.join(str(o) for o in q['options'])}")
            else:
                lines.append(f"  Open Q: {question_text(q).strip()}")
        parts.append("\n".join(lines))
    decisions = [d for d in (ctx.get("decisions") or []) if isinstance(d, dict)]
    if decisions:
        d_lines = ["[Decisions]"]
        for d in decisions:
            if d.get("context"):
                d_lines.append(f"  - {d.get('id', '-')} context: {d['context']}")
            words_tag = f' (human: "{d["words"]}")' if d.get("words") else ""
            d_lines.append(f"  - {d.get('id', '-')}: {d.get('question', '')} -> {d.get('answer', '')}{words_tag}")
        parts.append("\n".join(d_lines))
    notes = [n for n in (ctx.get("notes") or []) if isinstance(n, dict)]
    if notes:
        n_lines = ["[Notes]"]
        for n in notes:
            n_lines.append(f"  - #{n.get('n', '?')} [{n.get('status', 'open')}/{n.get('cause', '')}]: {n.get('text', '')}")
        parts.append("\n".join(n_lines))
    if not parts:
        return
    print("\n--- Task context (durable) ---\n")
    print("\n\n".join(parts) + "\n")


def _print_next(payload: dict[str, Any], *, as_json: bool, details: bool) -> int:
    if as_json:
        out = dict(payload)
        if not details:
            out.pop("guide", None)
            if isinstance(out.get("knowledge"), dict):
                out["knowledge"] = {
                    k: v for k, v in out["knowledge"].items() if not k.endswith("_md")
                }
            if isinstance(out.get("context"), dict):
                out["context"] = {
                    k: v for k, v in out["context"].items() if k not in ("handoff_md", "available_skills")
                }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if payload["scope"] == "task":
        proj_tag = f" · Project: {payload['project']}" if payload.get("project") else ""
        disp = payload.get("display_status") if isinstance(payload.get("display_status"), dict) else {}
        state_tag = f" · State: {disp['label']}" if disp.get("label") else ""
        print(f"Task: {payload['id']} · Status: {payload['status']}{state_tag} · Stage: {payload['stage']}{proj_tag}")
        if payload.get("goal"):
            print(f"Goal: {payload['goal']}")
        if disp.get("reason"):
            print(f"Reason: {disp['reason']}")
        for line in queue_lines(disp["queue"], payload["resources"]):
            print(line)
        if payload.get("last_worker_result"):
            print("Last worker: " + json.dumps(payload["last_worker_result"], ensure_ascii=False))
        wt = payload.get("worktree")
        br = payload.get("branch")
        if wt and br:
            print(f"Worktree: {wt} (branch {br})")
        elif wt:
            print(f"Worktree: {wt}")
        elif br:
            print(f"Branch: {br}")
        selection = payload.get("executor_selection")
        if selection:
            print("Executors:")
            print("\n".join(executor_selection_lines(selection)))
            for option in selection.get("options", []):
                print(f"  {option['profile']}")
                for tier, ec in option["tiers"].items():
                    parts = [ec["provider"], ec["model"]]
                    if ec.get("effort"):
                        parts.append(ec["effort"])
                    print(f"    {tier.capitalize()}  {' / '.join(parts)}")
                for row in option["assignments"]:
                    if row["override"]:
                        print(f"    {format_tier_assignment(row)}")
                for problem in option["problems"]:
                    print(f"    {problem}")
                if option["command"]:
                    print(f"    $ {option['command']}")
        elif "executor_selection" in payload:
            print("Executors: invalid task run configuration")
        elif isinstance(ex := payload.get("executors"), dict):
            parts = [f"{role}={value}" for role, value in ex.items() if value and value != "-"]
            print("Executors: " + (" · ".join(parts) if parts else "selection pending"))
        ctx = payload.get("context")
        if isinstance(ctx, dict):
            if ctx.get("herdr_terminal"):
                print(f"Herdr: {ctx['herdr_terminal']}")
            if ctx.get("dashboard_url"):
                print(f"Dashboard: {ctx['dashboard_url']}")
    elif payload["scope"] == "project":
        print(f"Project: {payload['project']}")
    elif payload["scope"] == "global":
        facs = ", ".join(payload.get("factories") or []) or "(none)"
        print(f"Runweld Global Factory (factories: {facs})")
    else:
        print("Outside Git repository")

    for task in payload.get("tasks", []):
        for line in queue_lines(task["queue"], payload["resources"]):
            print(f"{task['id']}: {line}")

    actions = payload.get("actions") or []
    if not actions:
        print("No remaining actions.")
    else:
        print("Next actions:")
        for a in actions:
            tag = f"[{a['kind']}]"
            extra = f" ({a['role']})" if a.get("role") else ""
            print(f"  {tag:<7} {a['summary']}{extra}")
            if a.get("command"):
                print(f"          $ {a['command']}")

    if details:
        ctx = payload.get("context")
        if isinstance(ctx, dict):
            _print_durable_context(ctx)
        kn = payload.get("knowledge")
        if isinstance(kn, dict) and any(kn.get(k) for k in ("agents_md", "knowledge_md", "lessons_md", "shared_lessons_md", "local_secrets_path")):
            print("\n--- Project knowledge (from factory) ---\n")
            if kn.get("agents_md"):
                print(f"[AGENTS.md: {kn['agents_path']}]\n{kn['agents_md']}\n")
            if kn.get("knowledge_md"):
                print(f"[knowledge.md: {kn['knowledge_path']}]\n{kn['knowledge_md']}\n")
            if kn.get("shared_lessons_md"):
                print(f"[Shared lessons: {kn['shared_lessons_path']}]\n{kn['shared_lessons_md']}\n")
            if kn.get("lessons_md"):
                print(f"[Project lessons: {kn['lessons_path']}]\n{kn['lessons_md']}\n")
            if kn.get("local_secrets_path"):
                keys = ", ".join(kn.get("local_secret_env_keys") or []) or "(none)"
                accts = ", ".join(kn.get("local_secret_account_keys") or []) or "(none)"
                print(f"[Local secrets (machine-only): {kn['local_secrets_path']} — env={keys}; accounts={accts}]\n")
        if payload.get("guide"):
            print("\n--- Current stage instructions ---\n")
            print(payload["guide"], end="")
    elif payload.get("guide_source"):
        print(f"\nTip: pass `--details` to print verbatim stage instructions ({payload['guide_source']}).")
    return 0


def cmd_next(args: Any) -> int:
    payload = build_next_payload(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    return _print_next(payload, as_json=args.json, details=args.details)
