"""Stage 7 (judge + hybrid land), Stage 8 (human-gate), and Stage 9 (finish)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from runweld.cli.commands.build_review import (
    _current_cycle,
    _open_fix,
    _open_round,
    checks_satisfied,
    open_defects_and_failures,
    project_knowledge_lines,
    project_knowledge_summary,
    require_cycle_evidence_ready,
    require_round_limit_verdict,
    round_human_notes,
)
from runweld.engine.machine import (
    record_history,
    require_registered,
    require_stage,
    transition,
)
from runweld.errors import RunweldError
from runweld.factory.config import factory_retention_days, load_project_knowledge
from runweld.factory.models import TaskRef
from runweld.git_ops.land_finish import (
    create_land_backup,
    delete_merged_branch,
    delete_task_backups,
    land_history_requires_summary,
    local_merge,
    revert_land_backup,
    verify_land_tree,
)
from runweld.git_ops.verify import (
    current_branch,
    git,
    head_sha,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
)
from runweld.git_ops.worktree import cleanup_task_worktree
from runweld.guides.loader import load_role_guide, load_stage_guide
from runweld.prompts import render_prompt
from runweld.state.schema import (
    NOTE_CAUSES,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    utc_now,
)
from runweld.state.store import (
    atomic_write_text,
    load_state,
    mutate_state,
    read_direct_bytes,
    resolve_task_ref,
    sha256_json,
    sha256_text,
    task_worktree_path,
)

MAX_CONSECUTIVE_JUDGE_ROUNDS = 3


def _resolve_task(args: argparse.Namespace) -> TaskRef:
    return resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=getattr(args, "id", None),
    )


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def _require_evidence_ready(st: dict[str, Any], tree: Path, *, allow_e2e_exception: bool = False) -> tuple[dict[str, Any], str]:
    return require_cycle_evidence_ready(st, tree, allow_e2e_exception=allow_e2e_exception)


# ---------------------------------------------------------------------------
# Stage 7: judge {brief|answer|verdict|land|guide}
# ---------------------------------------------------------------------------

def cmd_judge_guide(_args: Any) -> int:
    print(load_stage_guide("judge"), end="")
    return 0


def cmd_judge_brief(args: Any) -> int:
    """STRICTLY read-only judge brief generator (NEVER silently mutates task state!)."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review", "judge")
    tree = task_worktree_path(task_ref, st)
    require_on_branch(tree, st["branch"])
    cycle, cur_head = _require_evidence_ready(st, tree, allow_e2e_exception=bool(args.note))

    pq = st["judge"].get("pending_question")
    if pq and not pq.get("answer"):
        raise RunweldError(
            "question-unanswered",
            f"human has not answered the pending judge question yet: {pq['text']!r}",
            f"record the human's answer explicitly via `runweld judge answer {tid} --text \"...\"`",
        )

    ec = resolve_role_executor(st["run"], "judge")
    ec_label = " / ".join(p for p in (ec.get("provider"), ec.get("model"), ec.get("effort")) if p)
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    open_items = open_defects_and_failures(st, cycle, cur_head)
    brief_path = tdir / "briefs" / f"judge-cycle-{cycle['id']}.md"
    content = render_prompt(
        "judge",
        task_id=tid,
        cycle_id=cycle["id"],
        executor=ec_label,
        worktree=str(tree),
        branch=st["branch"],
        head=cur_head,
        gate_level=cycle["gate_level"],
        spec_file=str(tdir / "spec.md"),
        plan_file=str(tdir / "plan.md"),
        knowledge_block="\n".join(knowledge_lines),
        question_answer_block=(f"- **Human answer to question:** {pq['answer']}" if pq and pq.get("answer") else ""),
        note_block=(f"- **Evidence note:** {args.note}" if args.note else ""),
        items_block="\n".join([f"- `{i['id']}` ({i['kind']}): {i['summary']}" for i in open_items] or ["- None"]),
        output_instructions=(
            "## Verdict commands\n\n"
            f'- `runweld judge verdict pass {tid} --report "..." --engine <name> --predicted pass|round`\n'
            f'- `runweld judge verdict round {tid} --report "..." --note "text" <cause> [--question "..."]`\n'
            f'- `runweld judge verdict question {tid} --report "..." --question "..."`\n'
            f'- `runweld judge verdict evidence-owed {tid} --owed reviewer|verify --report "..."`'
        ),
        role_guide=load_role_guide("judge").strip(),
    )
    atomic_write_text(brief_path, content)
    return _emit(
        {
            "id": tid,
            "cycle": cycle["id"],
            "head": cur_head,
            "brief": str(brief_path),
            "executor": ec,
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        as_json=args.json,
        lines=[f"Wrote judge brief (judge): {brief_path}"],
    )


def cmd_judge_answer(args: Any) -> int:
    """Explicitly record the human's answer to a pending judge question."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    ans = require_nonempty(args.text, "--text")
    with mutate_state(task_ref) as st:
        require_stage(st, "judge", "review")
        pq = st["judge"].get("pending_question")
        if not pq:
            raise RunweldError("no-question", "there is no pending judge question to answer")
        if pq.get("answer"):
            raise RunweldError("already-answered", "the pending judge question already has an answer")
        pq["answer"] = ans
        pq["answered_at"] = utc_now()
        record_history(st, "judge.answer", ans[:80])
    run_res: dict[str, Any] | None = None
    if getattr(args, "run", False):
        runner_bins: dict[str, str] = {}
        for item in getattr(args, "runner_bin", None) or []:
            if "=" not in item:
                raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
            k, v = item.split("=", 1)
            runner_bins[k.strip().lower()] = v.strip()
        from runweld.engine.supervisor import run_supervised

        run_res = run_supervised(task_ref, detach=getattr(args, "detach", False), runner_bins=runner_bins)
    payload = {**pq, "run": run_res} if run_res is not None else pq
    _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Recorded human answer for `{tid}`."
            + (f" Run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')}" if isinstance(run_res, dict) else f" Next: `runweld run {tid}`."),
            *([str(run_res["error"])] if run_res and run_res.get("error") else []),
        ],
    )
    return int(run_res is not None and not run_res.get("ok"))


def cmd_judge_verdict(args: Any, *, kind: str) -> int:
    """Record a judge verdict (pass | round | question | evidence-owed).

    A `round` verdict can also carry `--question`, stored independently in
    `judge.pending_question` so the question is preserved across the round.
    """
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    report = require_nonempty(args.report, "--report")

    with mutate_state(task_ref) as st:
        require_stage(st, "review", "judge")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cycle = _current_cycle(st)
        cur_head = head_sha(tree)

        round_override = None
        blocker = st.get("build_blocker") or {}
        if blocker.get("reason") == "max_auto_rounds":
            if kind != "pass":
                raise RunweldError("round-limit", "the judge round is awaiting a human decision", f"see `runweld next {tid}`")
            round_override = require_round_limit_verdict(st, blocker, cur_head)

        if kind == "evidence-owed":
            if _open_fix(cycle):
                raise RunweldError("fix-open", "cannot request evidence-owed while a fix is open")
            verdict = {
                "cycle": cycle["id"],
                "head": cur_head,
                "kind": "evidence-owed",
                "owed": args.owed,
                "cases": list(args.case or []),
                "prior_reviews": len(cycle.get("reviews", [])),
                "prior_results": len(cycle.get("results", [])),
                "report": report,
                "at": utc_now(),
            }
            st["judge"]["verdicts"].append(verdict)
            transition(st, "review", action="judge.verdict.evidence-owed", detail=f"owed={args.owed}")
            return _emit(verdict, as_json=args.json, lines=[f"Recorded `evidence-owed` ({args.owed}) for `{tid}`."])

        # Substantive verdicts (pass / round / question) require full current evidence
        cycle, cur_head = _require_evidence_ready(st, tree, allow_e2e_exception=bool(getattr(args, "evidence_note", None)))
        _all_chk, _missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)

        # Cannot pass while an unanswered pending_question still exists!
        pq = st["judge"].get("pending_question")
        if kind == "pass" and pq and not pq.get("answer"):
            raise RunweldError(
                "question-unanswered",
                f"cannot pass while human question remains unanswered: {pq['text']!r}",
                f"get the human's answer and run `runweld judge answer {tid} --text \"...\"` first",
            )
        if kind == "pass" and failed_req:
            raise RunweldError(
                "mandatory-check-failed",
                f"cannot pass while mandatory check(s) failed: {', '.join(failed_req)}",
                "fix the mandatory check failures and rerun checks",
            )

        substantive = [v for v in st["judge"]["verdicts"] if v["kind"] != "evidence-owed"]
        is_first = len(substantive) == 0
        if is_first:
            if not getattr(args, "predicted", None) or not getattr(args, "engine", None):
                raise RunweldError(
                    "first-verdict-fields",
                    "first substantive verdict requires `--predicted pass|round` and `--engine NAME`",
                    "pass both `--predicted` and `--engine`",
                )
            engine = require_single_line(args.engine, "--engine")
            judge_md = tdir / "judge.md"
            atomic_write_text(
                judge_md,
                f"# Judge Record — `{tid}`\n\n- Engine: {engine}\n- Predicted: {args.predicted}\n- At: {utc_now()}\n\n{report}\n",
            )

        # Check all open items have explicit --decide on pass/round
        decisions = [{"id": d[0], "action": d[1], "reason": d[2]} for d in (getattr(args, "decide", None) or [])]
        decided_ids = {d["id"] for d in decisions}
        if kind in ("pass", "round"):
            open_items = open_defects_and_failures(st, cycle, cur_head)
            undecided = [i["id"] for i in open_items if i["id"] not in decided_ids]
            if round_override:
                decisions.extend({"id": item_id, "action": "let-through", "reason": report} for item_id in undecided)
                undecided = []
            if undecided:
                raise RunweldError(
                    "undecided-items",
                    f"verdict must decide open item(s): {', '.join(undecided)}",
                    "add `--decide ID let-through|round REASON` for each open item",
                )

        # Store independent pending_question if asked (on EITHER `question` OR combined `round --question`)!
        q_text = getattr(args, "question", None)
        if q_text:
            st["judge"]["pending_question"] = {
                "text": require_nonempty(q_text, "--question"),
                "asked_at": utc_now(),
                "answer": None,
                "answered_at": None,
            }
        elif kind == "pass" and pq and pq.get("answer"):
            # Clear answered question once judge passes
            st["judge"]["pending_question"] = None

        stopped = False
        stop_reason = None
        added_notes: list[dict[str, Any]] = []
        if kind == "round":
            raw_notes = getattr(args, "note", None) or []
            if not raw_notes:
                raise RunweldError("missing-note", "verdict `round` requires at least one `--note TEXT CAUSE`")
            st["judge"]["judge_rounds_streak"] += 1
            if st["judge"]["judge_rounds_streak"] > MAX_CONSECUTIVE_JUDGE_ROUNDS:
                stopped = True
                stop_reason = f"exceeded cap of {MAX_CONSECUTIVE_JUDGE_ROUNDS} consecutive judge rounds"
            else:
                for text_val, cause_val in raw_notes:
                    if cause_val not in NOTE_CAUSES:
                        raise RunweldError("bad-cause", f"invalid note cause {cause_val!r}")
                    note_n = len(st["notes"]) + 1
                    note_obj = {
                        "n": note_n,
                        "text": require_nonempty(text_val, "--note text"),
                        "cause": cause_val,
                        "author": "judge",
                        "status": "open",
                        "round": None,
                        "source": None,
                        "at": utc_now(),
                    }
                    st["notes"].append(note_obj)
                    added_notes.append(note_obj)

        verdict = {
            "cycle": cycle["id"],
            "head": cur_head,
            "kind": kind,
            "report": report,
            "predicted": getattr(args, "predicted", None),
            "engine": getattr(args, "engine", None),
            "decisions": decisions,
            "notes": [n["n"] for n in added_notes],
            "question": q_text,
            "stopped": stopped,
            "stop_reason": stop_reason,
            "at": utc_now(),
        }
        if kind == "pass":
            st["judge"]["judge_rounds_streak"] = 0
        if round_override:
            deferred_notes = []
            for note in st["notes"]:
                if note["n"] in round_override.get("notes", []) and note["author"] == "judge" and note["status"] == "open":
                    note["status"] = "superseded"
                    deferred_notes.append(note["n"])
            verdict["round_override"] = {"notes": deferred_notes, "items": open_items}
            st["build_blocker"] = None
            _write_notes_md(tdir, st)
        st["judge"]["verdicts"].append(verdict)
        transition(st, "judge", action=f"judge.verdict.{kind}", detail=stop_reason or kind)

    lines = [f"Recorded judge verdict `{kind}` for `{tid}`."]
    if stopped:
        next_step = "fix the mandatory checks and obtain a fresh verdict" if failed_req else "escalate to land / human-gate"
        lines.append(f"Round cap reached ({stop_reason}) — {next_step}.")
    elif kind == "pass":
        lines.append(f"Next: `runweld judge land backup {tid}`.")
    elif kind == "round":
        lines.append(f"Next: `runweld build round start {tid}`" + (" (and remember: pending human question is preserved!)" if q_text else "."))
    elif kind == "question":
        lines.append(f"Ask human: {q_text}\nThen record answer with `runweld judge answer {tid} --text \"...\"`.")
    return _emit(verdict, as_json=args.json, lines=lines)


# ---------------------------------------------------------------------------
# Stage 7b: Hybrid judge land {backup|verify|accept-diff|revert}
# ---------------------------------------------------------------------------

def _require_judge_passed(st: dict[str, Any]) -> dict[str, Any]:
    verdicts = st["judge"].get("verdicts", [])
    if not verdicts:
        raise RunweldError("no-verdict", "judge has not issued a verdict yet")
    last = verdicts[-1]
    if last["kind"] != "pass" and not last.get("stopped"):
        raise RunweldError("not-passed", f"last judge verdict is `{last['kind']}`, expected `pass`")
    pq = st["judge"].get("pending_question")
    if pq and not pq.get("answer"):
        raise RunweldError("question-unanswered", "cannot land while a judge question is unanswered")
    cycle = _current_cycle(st)
    if last["cycle"] != cycle["id"]:
        raise RunweldError("verdict-cycle-mismatch", "the verdict applies to a different review cycle")
    _, missing, failed = checks_satisfied(st, cycle, last["head"])
    required = set((st["run"].get("checks") or {}).get("required") or [])
    unpassed = failed + [cmd for cmd in missing if cmd in required]
    if unpassed:
        raise RunweldError(
            "mandatory-check-failed",
            f"cannot land without passing mandatory check(s): {', '.join(unpassed)}",
            "fix the mandatory checks and obtain a fresh verdict",
        )
    return last


def _current_land_backup(st: dict[str, Any], verdict: dict[str, Any]) -> dict[str, Any] | None:
    for b in reversed(st["judge"]["land"].get("backups", [])):
        if (b.get("verdict_head") or b.get("head")) == verdict["head"] and (
            b.get("cycle") is None or b.get("cycle") == verdict["cycle"]
        ):
            return b
    return None


def cmd_judge_land_backup(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        last = _require_judge_passed(st)
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cur_head = head_sha(tree)
        if cur_head != last["head"]:
            raise RunweldError(
                "verdict-head-mismatch",
                f"HEAD {cur_head[:12]} does not match passed judge verdict HEAD {last['head'][:12]}",
                "reset to the judged commit or re-verify and obtain a new judge verdict",
            )
        backup = create_land_backup(project, tree, st["branch"])
        backup["verdict_head"] = last["head"]
        backup["cycle"] = last["cycle"]
        st["judge"]["land"]["backups"].append(backup)
        st["judge"]["land"]["recorded"] = None
        st["judge"]["land"]["verified"] = None
        record_history(st, "judge.land.backup", f"{backup['branch']} tree={backup['tree_id'][:12]}")
    return _emit(
        backup,
        as_json=args.json,
        lines=[
            f"Created backup `{backup['branch']}` (tree `{backup['tree_id'][:12]}`).",
            f"Prepare reviewable commits per `runweld judge guide`, then use `runweld judge land record {tid} --head <sha>`.",
        ],
    )


def cmd_judge_land_record(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        verdict = _require_judge_passed(st)
        backup = _current_land_backup(st, verdict)
        if not backup:
            raise RunweldError("no-backup", "create a backup for the current verdict first", f"run `runweld judge land backup {tid}`")
        if args.backup and backup["branch"] != args.backup:
            raise RunweldError("land-backup-stale", "the judged backup changed while landing")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)
        cur_head = head_sha(tree)
        if resolve_commit(tree, args.head) != cur_head:
            raise RunweldError("land-stale", "the reported landing commit does not match current HEAD")
        summary = require_nonempty(args.summary, "--summary") if args.summary is not None else None
        if summary is None:
            if land_history_requires_summary(tree, st["base"], cur_head):
                raise RunweldError("land-history-unexplained", "explain the split or retained commit history with --summary")
            summary = "Retained the reviewed history." if cur_head == backup["head"] else "Prepared reviewable history."
        record = {
            "backup_branch": backup["branch"],
            "backup_head": backup["head"],
            "head": cur_head,
            "summary": summary,
            "at": utc_now(),
        }
        st["judge"]["land"]["recorded"] = record
        record_history(st, "judge.land.record", f"{backup['branch']} -> {cur_head[:12]}")
    return _emit(record, as_json=args.json, lines=[f"Recorded landing at {cur_head[:12]}. Next: `runweld judge land verify {tid}`."])


def landing_record_matches(st: dict[str, Any], backup: dict[str, Any], head: str) -> bool:
    record = st["judge"]["land"].get("recorded") or {}
    return (
        record.get("backup_branch") == backup["branch"]
        and record.get("backup_head") == backup["head"]
        and record.get("head") == head
    )


def _check_landed_tree(st: dict[str, Any], tree: Path, backup: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    matches, info = verify_land_tree(tree, st["branch"], backup)
    if not landing_record_matches(st, backup, info["head"]):
        raise RunweldError(
            "land-not-recorded",
            "landing has no record for the current backup and HEAD",
            f"review the history and run `runweld judge land record {st['id']} --head {info['head']}`",
        )
    return matches, info


def cmd_judge_land_verify(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        last = _require_judge_passed(st)
        backup = _current_land_backup(st, last)
        if not backup:
            raise RunweldError(
                "no-backup",
                f"create a backup for current verdict (cycle {last['cycle']}, HEAD {last['head'][:12]}) before verifying land",
                f"run `runweld judge land backup {tid}`",
            )
        tree = task_worktree_path(task_ref, st)
        matches, info = _check_landed_tree(st, tree, backup)
        if not matches:
            diff = git("diff", "--stat", backup["head"], info["head"], "--", cwd=tree).stdout.rstrip()
            raise RunweldError(
                "land-tree-mismatch",
                f"HEAD tree `{info['actual_tree_id'][:12]}` differs from checked backup `{info['expected_tree_id'][:12]}`\n{diff}",
                f"run `runweld judge land revert {tid}` or explicitly accept hook diff via `runweld judge land accept-diff {tid} --note \"...\"`",
            )
        st["judge"]["land"]["verified"] = {**info, "diff_accepted_note": None}
        transition(st, "human-gate", action="judge.land.verify", detail=f"head={info['head'][:12]}")
    return _emit(
        info,
        as_json=args.json,
        lines=[
            f"Land verified for `{tid}` — tree `{info['actual_tree_id'][:12]}` matches backup identically.",
            f"Next stage: `human-gate` (`runweld human-gate page write {tid} ...`).",
        ],
    )


def cmd_judge_land_accept_diff(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    note = require_nonempty(args.note, "--note")
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        last = _require_judge_passed(st)
        backup = _current_land_backup(st, last)
        if not backup:
            raise RunweldError(
                "no-backup",
                f"no backup exists for current verdict (cycle {last['cycle']}, HEAD {last['head'][:12]})",
                f"run `runweld judge land backup {tid}`",
            )
        tree = task_worktree_path(task_ref, st)
        matches, info = _check_landed_tree(st, tree, backup)
        if matches:
            raise RunweldError("land-no-diff", "the tree matches the checked backup", f"run `runweld judge land verify {tid}`")
        st["judge"]["land"]["verified"] = {**info, "diff_accepted_note": note}
        transition(st, "human-gate", action="judge.land.accept-diff", detail=note)
    return _emit(
        st["judge"]["land"]["verified"],
        as_json=args.json,
        lines=[f"Accepted land tree diff for `{tid}` ({note}). Next stage: `human-gate`."],
    )


def cmd_judge_land_revert(args: Any) -> int:
    """Reset the branch to a land backup (allowed only in `judge` or `human-gate`)."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge", "human-gate")
        backups = st["judge"]["land"]["backups"]
        if not backups:
            raise RunweldError("no-backup", "no land backup to revert to")
        verdicts = st["judge"].get("verdicts", [])
        last = verdicts[-1] if verdicts else None
        target_backup = None
        if last and (last["kind"] == "pass" or last.get("stopped")):
            target_backup = _current_land_backup(st, last)
        if target_backup is None:
            target_backup = backups[-1]
        tree = task_worktree_path(task_ref, st)
        restored = revert_land_backup(tree, st["branch"], target_backup, force=bool(getattr(args, "force", False)))
        st["judge"]["land"]["recorded"] = None
        st["judge"]["land"]["verified"] = None
        st["human_gate"]["page"] = None
        st["judge"]["land"]["stops"].append({"kind": "revert", "backup": target_backup["branch"], "at": utc_now()})
        transition(st, "judge", action="judge.land.revert", detail=f"restored {restored[:12]}")
    return _emit(
        {"id": tid, "restored_head": restored, "stage": "judge"},
        as_json=args.json,
        lines=[f"Reverted `{tid}` to `{target_backup['branch']}` ({restored[:12]})."],
    )


# ---------------------------------------------------------------------------
# Stage 8: human-gate {page {write|show}|note {add|edit|drop}|accept|guide}
# ---------------------------------------------------------------------------

def cmd_human_gate_guide(_args: Any) -> int:
    print(load_stage_guide("human-gate"), end="")
    return 0


def human_gate_page_revision(page: dict[str, Any]) -> str:
    """Return a deterministic revision digest bound to the exact acceptance page content and HEAD."""
    existing = page.get("revision")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    guide_digest = page.get("guide_digest") or sha256_text((page.get("guide") or "") + "\n")
    return sha256_json(
        {
            "head": page.get("head"),
            "land_tree_id": page.get("land_tree_id"),
            "guide_digest": guide_digest,
            "message": page.get("message"),
            "at": page.get("at"),
        }
    )[:16]


def compute_live_human_gate_page_revision(
    task_dir: Path,
    page: dict[str, Any],
    *,
    direct: bool = False,
) -> tuple[str, bool]:
    """Compute the live acceptance-page revision against `<task>/guide.md` on disk.

    Returns `(revision, guide_drifted)` where `guide_drifted` is True whenever
    `<task>/guide.md` was modified, replaced, or removed after publication.
    """
    expected_digest = page.get("guide_digest") or sha256_text((page.get("guide") or "") + "\n")
    guide_path = task_dir / "guide.md"
    live_digest: str | None = None
    try:
        if direct:
            live_text = read_direct_bytes(guide_path).decode("utf-8")
        elif not guide_path.is_file() or guide_path.is_symlink():
            live_text = None
        else:
            live_text = guide_path.read_text(encoding="utf-8")
        if live_text is not None:
            live_digest = sha256_text(live_text)
    except (OSError, UnicodeError):
        live_digest = None

    if live_digest == expected_digest:
        return human_gate_page_revision(page), False

    live_rev = sha256_json(
        {
            "head": page.get("head"),
            "land_tree_id": page.get("land_tree_id"),
            "guide_digest": live_digest or "missing",
            "message": page.get("message"),
            "at": page.get("at"),
        }
    )[:16]
    return live_rev, True


def cmd_human_gate_page_write(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    if args.guide_file:
        p = Path(args.guide_file)
        if not p.is_file():
            raise RunweldError("no-guide-file", f"guide file {args.guide_file!r} does not exist")
        guide_text = require_nonempty(p.read_text(encoding="utf-8"), "--guide-file")
    else:
        guide_text = require_nonempty(args.guide or "", "--guide")

    with mutate_state(task_ref) as st:
        require_stage(st, "human-gate")
        land_v = st["judge"]["land"].get("verified")
        if not land_v:
            raise RunweldError("no-land", "verify land before publishing human-gate page", f"run `runweld judge land verify {tid}`")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)
        cur_head = head_sha(tree)
        if cur_head != land_v["head"]:
            raise RunweldError("land-stale", "HEAD moved after land verify", f"re-verify land or start a round")
        fin_how = (st["run"].get("finish") or {}).get("how", "ff-only")
        if fin_how in ("no-ff", "merge-request") and not (args.message and args.message.strip()):
            raise RunweldError("no-message", f"finish mode `{fin_how}` requires `--message TEXT` on the human-gate page")

        verdict = (st["judge"]["verdicts"] or [{}])[-1]
        review_details = []
        if override := verdict.get("round_override"):
            review_details.extend(
                f"- Judge note #{n['n']} [{n['cause']}]: {n['text']}"
                for n in st["notes"]
                if n["n"] in override["notes"]
            )
            decision_reasons = {d["id"]: d["reason"] for d in verdict["decisions"]}
            review_details.extend(
                f"- {item['id']}: {item['summary']} ({decision_reasons[item['id']]})"
                for item in override["items"]
            )
        if review_details:
            deferred = "\n".join(["## Deferred judge feedback", "", *review_details])
            if deferred not in guide_text:
                guide_text += "\n\n" + deferred
        if diff_note := land_v.get("diff_accepted_note"):
            exception = f"## Accepted landing difference\n\n{diff_note}"
            if exception not in guide_text:
                guide_text += "\n\n" + exception

        page_at = utc_now()
        page_msg = args.message.strip() if args.message else None
        guide_disk = guide_text + "\n"
        page = {
            "guide": guide_text,
            "guide_digest": sha256_text(guide_disk),
            "message": page_msg,
            "head": cur_head,
            "land_tree_id": land_v["actual_tree_id"],
            "at": page_at,
        }
        page["revision"] = human_gate_page_revision(page)
        st["human_gate"]["page"] = page
        atomic_write_text(tdir / "guide.md", guide_disk)
        record_history(st, "human-gate.page.write", f"head={cur_head[:12]}")
    return _emit(page, as_json=args.json, lines=[f"Published human-gate page for `{tid}` (saved to `{tdir / 'guide.md'}`)."])


def cmd_human_gate_page_show(args: Any) -> int:
    task_ref = _resolve_task(args)
    tid = task_ref.task_id
    st = load_state(task_ref)
    page = st["human_gate"].get("page")
    if not page:
        raise RunweldError("no-page", f"no human-gate page published yet for `{tid}`")
    if args.json:
        print(json.dumps(page, indent=2, ensure_ascii=False))
    else:
        print(page["guide"])
    return 0


def cmd_human_gate_note_add(args: Any) -> int:
    """Record a human feedback note (allowed during active build/review/judge/human-gate)."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    if args.cause not in NOTE_CAUSES:
        raise RunweldError("bad-cause", f"invalid cause {args.cause!r}")
    with mutate_state(task_ref) as st:
        require_stage(st, "build", "review", "judge", "human-gate")
        n = len(st["notes"]) + 1
        note = {
            "n": n,
            "text": require_nonempty(args.text, "--text"),
            "cause": args.cause,
            "author": "human",
            "status": "task" if args.cause == "task" else "open",
            "round": None,
            "source": None,
            "at": utc_now(),
        }
        st["notes"].append(note)
        _write_notes_md(tdir, st)
        record_history(st, "human-gate.note.add", f"#{n} ({args.cause})")
    return _emit(note, as_json=args.json, lines=[f"Added note #{n} ({args.cause}) to `{tid}`."])


def cmd_human_gate_note_edit(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tdir = task_ref.task_dir
    with mutate_state(task_ref) as st:
        require_stage(st, "build", "review", "judge", "human-gate")
        note = next((x for x in st["notes"] if x["n"] == args.n), None)
        if not note:
            raise RunweldError("no-note", f"note #{args.n} does not exist")
        if args.text is not None:
            if note["status"] != "open" or note["author"] != "human":
                raise RunweldError("note-locked", f"note #{args.n} text can only be edited while open")
            note["text"] = require_nonempty(args.text, "--text")
        if args.cause is not None:
            if args.cause not in NOTE_CAUSES:
                raise RunweldError("bad-cause", f"invalid cause {args.cause!r}")
            note["cause"] = args.cause
        if args.source is not None:
            if note["author"] != "human":
                raise RunweldError("not-human-note", "only human notes take --source")
            rnd = _open_round(st)
            if not rnd or note not in round_human_notes(st, rnd):
                raise RunweldError("note-outside-round", f"note #{args.n} is outside the active feedback round")
            note["source"] = require_single_line(args.source, "--source")
        _write_notes_md(tdir, st)
        record_history(st, "human-gate.note.edit", f"#{args.n}")
    return _emit(note, as_json=args.json, lines=[f"Updated note #{args.n}."])


def cmd_human_gate_note_drop(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tdir = task_ref.task_dir
    with mutate_state(task_ref) as st:
        require_stage(st, "build", "review", "judge", "human-gate")
        note = next((x for x in st["notes"] if x["n"] == args.n), None)
        if not note:
            raise RunweldError("no-note", f"note #{args.n} does not exist")
        if note["status"] != "open" or note["author"] != "human":
            raise RunweldError("note-locked", f"only open human notes can be dropped")
        note["status"] = "dropped"
        _write_notes_md(tdir, st)
        record_history(st, "human-gate.note.drop", f"#{args.n}")
    return _emit(note, as_json=args.json, lines=[f"Dropped note #{args.n}."])


def _write_notes_md(tdir: Path, st: dict[str, Any]) -> None:
    open_l = [f"- #{n['n']} [{n['cause']}] ({n['author']}): {n['text']}" for n in st["notes"] if n["status"] in ("open", "in-round")]
    task_l = [f"- #{n['n']}: {n['text']}" for n in st["notes"] if n["status"] == "task"]
    done_l = [f"- #{n['n']} [{n['cause']}] (source: {n.get('source') or '-'}): {n['text']}" for n in st["notes"] if n["status"] == "resolved"]
    text = "\n".join(["# Notes", "", "## Open", *(open_l or ["- None"]), "", "## Tasks", *(task_l or ["- None"]), "", "## Resolved", *(done_l or ["- None"]), ""])
    superseded = [f"- #{n['n']} [{n['cause']}] ({n['author']}): {n['text']}" for n in st["notes"] if n["status"] == "superseded"]
    if superseded:
        text += "\n## Superseded\n" + "\n".join(superseded) + "\n"
    atomic_write_text(tdir / "notes.md", text)


def cmd_human_gate_accept(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    by = require_single_line(args.by, "--by")
    words = require_nonempty(args.words, "--words")

    with mutate_state(task_ref) as st:
        require_stage(st, "human-gate")
        page = st["human_gate"].get("page")
        if not page:
            raise RunweldError("no-page", "publish the human-gate page before accepting", f"run `runweld human-gate page write {tid} ...`")
        land_v = st["judge"]["land"].get("verified")
        if not land_v or land_v.get("head") != page.get("head"):
            raise RunweldError("land-stale", "verified land record does not match the human-gate page", f"run `runweld judge land verify {tid}`")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)
        cur_head = head_sha(tree)
        if cur_head != page["head"]:
            raise RunweldError("page-stale", "HEAD moved after the human-gate page was written")
        cur_page_rev, guide_drifted = compute_live_human_gate_page_revision(task_ref.task_dir, page, direct=False)
        if guide_drifted:
            raise RunweldError(
                "page-stale",
                "guide.md changed or is missing on disk after the human-gate page was published",
                f"re-publish the current guide with `runweld human-gate page write {tid} --guide-file ...` before accepting",
            )
        expected_page_rev = getattr(args, "page_revision", None)
        if expected_page_rev and expected_page_rev != cur_page_rev:
            raise RunweldError(
                "page-stale",
                f"acceptance page revision mismatch: got {expected_page_rev!r}, current is {cur_page_rev!r}",
                "reload and re-read the current acceptance page before accepting",
            )
        authorized = (st["plan"].get("approved") or {}).get("acceptor")
        if authorized and by != authorized:
            raise RunweldError(
                "unauthorized-acceptor",
                f"{by!r} is not the authorized acceptor ({authorized!r})",
                f"obtain acceptance from {authorized!r}",
            )
        st["human_gate"]["acceptance"] = {
            "by": by,
            "words": words,
            "head": cur_head,
            "page_at": page["at"],
            "page_revision": cur_page_rev,
            "at": utc_now(),
        }
        transition(st, "finish", action="human-gate.accept", detail=f"by {by}")
    return _emit(
        {"id": tid, "stage": "finish", "acceptance": st["human_gate"]["acceptance"]},
        as_json=args.json,
        lines=[f"Accepted `{tid}` by {by}. Next stage: `finish` (`runweld finish apply {tid}`)."],
    )


# ---------------------------------------------------------------------------
# Stage 9: finish {apply|link|confirm|cleanup|guide}
# ---------------------------------------------------------------------------

def cmd_finish_guide(_args: Any) -> int:
    print(load_stage_guide("finish"), end="")
    return 0


def _finalize_branches(project: Path, st: dict[str, Any]) -> tuple[list[str], bool]:
    """Delete recorded backups and merged task branch according to finish settings (after worktree removal)."""
    fin = st["run"]["finish"]
    deleted_backups: list[str] = []
    if fin.get("delete_backups", True):
        deleted_backups = delete_task_backups(project, st["judge"]["land"]["backups"])
    deleted_branch = False
    if fin.get("delete_branch", True):
        deleted_branch = delete_merged_branch(project, st["branch"])
    return deleted_backups, deleted_branch


def _complete_merge_and_cleanup(task_ref: TaskRef, st: dict[str, Any]) -> dict[str, Any]:
    leftovers = cleanup_task_worktree(task_ref, st)
    deleted_backups: list[str] = []
    deleted_branch = False
    if not leftovers:
        deleted_backups, deleted_branch = _finalize_branches(task_ref.project.checkout, st)
    st["status"] = "merged"
    st["finish"]["merged_at"] = utc_now()
    st["finish"]["cleanup_pending"] = leftovers
    record_history(
        st,
        "finish.merged",
        f"leftovers={len(leftovers)} deleted_branch={deleted_branch}",
    )
    return {
        "deleted_backups": deleted_backups,
        "deleted_branch": deleted_branch,
        "cleanup_pending": leftovers,
    }


def _write_report_and_prune(task_ref: TaskRef, final_state: dict[str, Any]) -> tuple[Path, list[dict[str, Any]]]:
    from runweld.engine.report import prune_expired_ephemeral_files, write_task_report

    report_path = write_task_report(task_ref, final_state)
    pruned = prune_expired_ephemeral_files(
        retention_days=factory_retention_days(task_ref.project.factory),
    )
    return report_path, pruned


def _verify_finish_prerequisites(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    action: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Independently verify mode, judge, land, live guide.md, acceptance, and HEAD before any finish operation."""
    tid = task_ref.task_id
    require_stage(st, "finish")

    fin = (st.get("run") or {}).get("finish") or {}
    how = fin.get("how", "ff-only")
    if action in ("link", "confirm") and how != "merge-request":
        raise RunweldError(
            "wrong-finish-mode",
            f"finish mode is `{how}`, not `merge-request`",
            f"run `runweld finish apply {tid}` for `{how}` integration",
        )

    _require_judge_passed(st)
    land_v = (st.get("judge") or {}).get("land", {}).get("verified")
    if not isinstance(land_v, dict) or not land_v.get("head"):
        raise RunweldError("no-land", "verified land record is required before finish", f"run `runweld judge land verify {tid}`")

    page = (st.get("human_gate") or {}).get("page")
    if not isinstance(page, dict) or not page.get("head"):
        raise RunweldError("no-page", "published human-gate page is required before finish")
    if page.get("head") != land_v.get("head"):
        raise RunweldError("page-stale", "human-gate page HEAD does not match verified land HEAD")

    cur_page_rev, guide_drifted = compute_live_human_gate_page_revision(task_ref.task_dir, page, direct=False)
    if guide_drifted:
        raise RunweldError(
            "page-stale",
            "guide.md changed or is missing on disk after publication",
            f"re-publish and re-accept the human-gate page for `{tid}`",
        )

    acc = (st.get("human_gate") or {}).get("acceptance")
    if not isinstance(acc, dict) or not acc.get("by") or not acc.get("words") or not acc.get("head"):
        raise RunweldError("not-accepted", "human acceptance is required before finish")
    if acc.get("head") != page.get("head"):
        raise RunweldError("acceptance-stale", "accepted commit does not match published human-gate page")
    if acc.get("page_at") and acc.get("page_at") != page.get("at"):
        raise RunweldError("acceptance-stale", "human-gate page was updated after acceptance")
    if acc.get("page_revision") and acc.get("page_revision") != cur_page_rev:
        raise RunweldError("acceptance-stale", "acceptance page revision no longer matches published page")

    tree = task_worktree_path(task_ref, st)
    project = task_ref.project.checkout
    branch = st["branch"]
    expected_head = acc["head"]

    if action in ("apply", "link"):
        require_on_branch(tree, branch)
        require_clean_tree(tree)
        if head_sha(tree) != expected_head:
            raise RunweldError("acceptance-stale", "HEAD changed after acceptance")
    elif action == "confirm":
        if st.get("workspace", "worktree") == "worktree":
            if tree.is_dir():
                require_on_branch(tree, branch)
                require_clean_tree(tree)
                if head_sha(tree) != expected_head:
                    raise RunweldError("acceptance-stale", "HEAD changed after acceptance")
        else:
            if tree.is_dir() and current_branch(tree) == branch:
                require_clean_tree(tree)
                if head_sha(tree) != expected_head:
                    raise RunweldError("acceptance-stale", "HEAD changed after acceptance")
        try:
            branch_sha = resolve_commit(project, f"refs/heads/{branch}")
        except RunweldError:
            branch_sha = None
        if branch_sha is not None and branch_sha != expected_head:
            raise RunweldError("acceptance-stale", "HEAD changed after acceptance")

    return fin, acc


def cmd_finish_apply(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    final_state: dict[str, Any] = {}
    with mutate_state(task_ref) as st:
        fin, _acc = _verify_finish_prerequisites(task_ref, st, action="apply")
        how = fin["how"]
        if how == "merge-request":
            return _emit(
                {"id": tid, "how": how, "branch": st["branch"], "target": fin["target"]},
                as_json=args.json,
                lines=[
                    f"Finish mode is `merge-request` for `{tid}`.",
                    f"Push `{st['branch']}` and open a PR/MR to `{fin['target']}`, then run:",
                    f"  runweld finish link <PR_URL> {tid}",
                ],
            )

        msg = (st["human_gate"].get("page") or {}).get("message")
        merge_info = local_merge(project, branch=st["branch"], target=fin["target"], how=how, message=msg)
        st["finish"]["merged_commit"] = merge_info.get("merged_head") or head_sha(project)
        cleanup = _complete_merge_and_cleanup(task_ref, st)
        final_state = json.loads(json.dumps(st))

    report_path, pruned = _write_report_and_prune(task_ref, final_state)
    payload = {
        "id": tid,
        "status": "merged",
        **merge_info,
        **cleanup,
        "report": str(report_path),
        "pruned": pruned,
    }
    lines = [f"Merged `{final_state['branch']}` into `{fin['target']}` ({how}, {merge_info['merged_head'][:12]})."]
    if cleanup["cleanup_pending"]:
        lines.append(f"Cleanup pending (unknown ignored files): {', '.join(cleanup['cleanup_pending'])}")
        lines.append(f"Remove them and run `runweld finish cleanup {tid}`.")
    else:
        lines.append("Worktree and allocated runtime cleaned up. Task complete.")
    lines.append(f"Report: {report_path}")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_finish_link(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    url = require_single_line(args.url, "URL")
    if not url.startswith(("http://", "https://")):
        raise RunweldError("bad-url", f"expected an http(s) PR/MR URL, got {url!r}")
    with mutate_state(task_ref) as st:
        _verify_finish_prerequisites(task_ref, st, action="link")
        st["finish"]["request_url"] = url
        record_history(st, "finish.link", url)
    return _emit(
        {"id": tid, "request_url": url},
        as_json=args.json,
        lines=[f"Linked PR/MR for `{tid}`: {url}", f"Once merged, run `runweld finish confirm {tid}`."],
    )


def cmd_finish_confirm(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    final_state: dict[str, Any] = {}
    with mutate_state(task_ref) as st:
        _verify_finish_prerequisites(task_ref, st, action="confirm")
        if not st["finish"].get("request_url"):
            raise RunweldError("no-request-url", "link the PR/MR URL before confirming merge", f"run `runweld finish link <URL> {tid}`")
        cleanup = _complete_merge_and_cleanup(task_ref, st)
        final_state = json.loads(json.dumps(st))

    report_path, pruned = _write_report_and_prune(task_ref, final_state)
    lines = [f"Confirmed merge of `{tid}` ({final_state['finish']['request_url']})."]
    if cleanup["cleanup_pending"]:
        lines.append(f"Cleanup pending: {', '.join(cleanup['cleanup_pending'])}. Run `runweld finish cleanup {tid}`.")
    lines.append(f"Report: {report_path}")
    return _emit(
        {"id": tid, "status": "merged", **cleanup, "report": str(report_path), "pruned": pruned},
        as_json=args.json,
        lines=lines,
    )


def cmd_finish_cleanup(args: Any) -> int:
    """Retry cleanup ONLY when status == merged and cleanup_pending is non-empty."""
    task_ref = _resolve_task(args)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    deleted_backups: list[str] = []
    deleted_branch = False
    with mutate_state(task_ref) as st:
        if st["status"] != "merged":
            raise RunweldError("not-merged", f"task `{tid}` is `{st['status']}`, not `merged`")
        leftovers = cleanup_task_worktree(task_ref, st)
        st["finish"]["cleanup_pending"] = leftovers
        if not leftovers:
            deleted_backups, deleted_branch = _finalize_branches(project, st)
        record_history(st, "finish.cleanup", f"remaining={len(leftovers)} deleted_branch={deleted_branch}")
    if leftovers:
        raise RunweldError(
            "cleanup-pending",
            f"unrecognized ignored files remain in worktree: {', '.join(leftovers)}",
            f"remove them manually and rerun `runweld finish cleanup {tid}`",
        )
    return _emit(
        {"id": tid, "cleanup_pending": [], "deleted_backups": deleted_backups, "deleted_branch": deleted_branch},
        as_json=args.json,
        lines=[f"Cleanup complete for `{tid}`."],
    )
