"""Stage 7 domain logic (`human-gate`: review page, feedback notes, and acceptance — Layer 2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld.core.io import atomic_write_text, read_direct_bytes, sha256_json, sha256_text
from runweld.core.schema import NOTE_CAUSES, require_nonempty, require_single_line, utc_now
from runweld.core.structured import (
    dedupe_judge_changes,
    unplanned_accepted_changes,
    unplanned_blocking_changes,
)
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha, require_clean_tree, require_on_branch
from runweld.guides.loader import load_stage_guide
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.guards import record_history, require_registered, require_stage, transition


def _open_round(st: dict[str, Any]) -> dict[str, Any] | None:
    rounds = st.get("rounds", [])
    if rounds and rounds[-1]["status"] == "open":
        return rounds[-1]
    return None


def _round_human_notes(st: dict[str, Any], rnd: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in st["notes"] if n["n"] in rnd["notes"] and n["author"] == "human" and n["status"] == "in-round"]


def human_gate_guide(_args: Any) -> WorkflowResult:
    text = load_stage_guide("human-gate")
    return WorkflowResult(data={"stage": "human-gate", "guide": text}, raw_text=text.removesuffix("\n"))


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


def _write_notes_md(tdir: Path, st: dict[str, Any]) -> None:
    open_l = [
        f"- #{n['n']} [{n['cause']}] ({n['author']}): {n['text']}"
        for n in st["notes"]
        if n["status"] in ("open", "in-round")
    ]
    task_l = [f"- #{n['n']}: {n['text']}" for n in st["notes"] if n["status"] == "task"]
    done_l = [
        f"- #{n['n']} [{n['cause']}] (source: {n.get('source') or '-'}): {n['text']}"
        for n in st["notes"]
        if n["status"] == "resolved"
    ]
    text = "\n".join(
        [
            "# Notes",
            "",
            "## Open",
            *(open_l or ["- None"]),
            "",
            "## Tasks",
            *(task_l or ["- None"]),
            "",
            "## Resolved",
            *(done_l or ["- None"]),
            "",
        ]
    )
    superseded = [
        f"- #{n['n']} [{n['cause']}] ({n['author']}): {n['text']}"
        for n in st["notes"]
        if n["status"] == "superseded"
    ]
    if superseded:
        text += "\n## Superseded\n" + "\n".join(superseded) + "\n"
    atomic_write_text(tdir / "notes.md", text)


def human_gate_page_write(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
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
            raise RunweldError("land-stale", "HEAD moved after land verify", "re-verify land or start a round")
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
        if not verdict.get("round_override"):
            deferred_minor_lines = [
                f"- `{d['id']}` ({d.get('severity') or 'minor'}): {d.get('summary') or d['id']} — recorded risk: {d['reason']}"
                for d in (verdict.get("dispositions") or [])
                if isinstance(d, dict) and d.get("action") == "let-through" and d.get("reason")
            ]
            if deferred_minor_lines:
                minor_section = "\n".join(
                    ["## Deferred minor findings & recorded risks", "", *deferred_minor_lines]
                )
                if minor_section not in guide_text:
                    guide_text += "\n\n" + minor_section
        unplanned_lines: list[str] = []
        seen_unplanned_lines: set[str] = set()

        def _add_unplanned_line(line: str) -> None:
            if line not in seen_unplanned_lines:
                seen_unplanned_lines.add(line)
                unplanned_lines.append(line)

        for ch in dedupe_judge_changes(unplanned_accepted_changes(verdict.get("changes"))):
            behavior = str(ch.get("behavior") or "").strip()
            why = str(ch.get("why") or "").strip()
            if behavior:
                _add_unplanned_line(f"- {behavior}" + (f" — {why}" if why else ""))
        raw_override_unplanned = list((verdict.get("round_override") or {}).get("unplanned_changes") or [])
        if verdict.get("stopped"):
            raw_override_unplanned.extend(unplanned_blocking_changes(verdict.get("changes")))
        override_unplanned = dedupe_judge_changes(raw_override_unplanned)
        for ch in override_unplanned:
            behavior = str(ch.get("behavior") or "").strip()
            if not behavior:
                continue
            if verdict.get("round_override"):
                deferral = (
                    f"deferred by human override: {verdict['report']}"
                    if verdict.get("report")
                    else "deferred by human override"
                )
            elif verdict.get("stopped"):
                deferral = str(verdict.get("stop_reason") or "stopped after consecutive judge rounds")
            else:
                deferral = "unmapped change"
            why = str(ch.get("why") or "").strip()
            reason = f"{deferral} (judge note: {why})" if why else deferral
            _add_unplanned_line(f"- {behavior} — {reason}")
        if unplanned_lines:
            unplanned_section = "\n".join(["## Unplanned changes noted by Judge", "", *unplanned_lines])
            if unplanned_section not in guide_text:
                guide_text += "\n\n" + unplanned_section
        advisory_lines = [
            f"- {note.strip()}"
            for note in (verdict.get("advisory_notes") or [])
            if isinstance(note, str) and note.strip()
        ]
        if advisory_lines:
            advisory_section = "\n".join(["## Judge diff coverage advisory", "", *advisory_lines])
            if advisory_section not in guide_text:
                guide_text += "\n\n" + advisory_section
        if diff_note := land_v.get("diff_accepted_note"):
            exception = f"## Accepted landing difference\n\n{diff_note}"
            if exception not in guide_text:
                guide_text += "\n\n" + exception

        approved_devs: list[dict[str, Any]] = [
            d for d in (verdict.get("approved_deviations") or []) if isinstance(d, dict)
        ]
        if not approved_devs:
            judged_heads = {h for h in (verdict.get("head"), cur_head) if isinstance(h, str) and h.strip()}
            approved_devs = [
                d
                for d in ((st.get("review") or {}).get("deviations") or [])
                if isinstance(d, dict) and d.get("head") in judged_heads
            ]
        if approved_devs:
            dev_lines = [
                f"- `{d['item_id']}` ({d.get('category', 'deviation')}) `{d.get('path', '')}`: "
                f"`{d.get('old_value', '')}` -> `{d.get('new_value', '')}` "
                f"— approved by {d.get('by', 'owner')} at `{str(d.get('head', ''))[:12]}`: {d.get('reason', '')}"
                + (
                    " *(baseline modified with zero product code changes)*"
                    if d.get("category") == "baseline_modified" and d.get("product_changed") is False
                    else ""
                )
                for d in approved_devs
            ]
            dev_section = "\n".join(["## Approved check & baseline deviations", "", *dev_lines])
            if dev_section not in guide_text:
                guide_text += "\n\n" + dev_section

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
    return WorkflowResult(
        data=page,
        lines=[f"Published human-gate page for `{tid}` (saved to `{tdir / 'guide.md'}`)."],
    )


def human_gate_page_show(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    tid = task_ref.task_id
    st = load_state(task_ref)
    page = st["human_gate"].get("page")
    if not page:
        raise RunweldError("no-page", f"no human-gate page published yet for `{tid}`")
    return WorkflowResult(data=page, raw_text=page["guide"])


def human_gate_note_add(args: Any) -> WorkflowResult:
    """Record a human feedback note (allowed during active build/review/judge/human-gate)."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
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
    return WorkflowResult(data=note, lines=[f"Added note #{n} ({args.cause}) to `{tid}`."])


def human_gate_note_edit(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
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
            if not rnd or note not in _round_human_notes(st, rnd):
                raise RunweldError("note-outside-round", f"note #{args.n} is outside the active feedback round")
            note["source"] = require_single_line(args.source, "--source")
        _write_notes_md(tdir, st)
        record_history(st, "human-gate.note.edit", f"#{args.n}")
    return WorkflowResult(data=note, lines=[f"Updated note #{args.n}."])


def human_gate_note_drop(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tdir = task_ref.task_dir
    with mutate_state(task_ref) as st:
        require_stage(st, "build", "review", "judge", "human-gate")
        note = next((x for x in st["notes"] if x["n"] == args.n), None)
        if not note:
            raise RunweldError("no-note", f"note #{args.n} does not exist")
        if note["status"] != "open" or note["author"] != "human":
            raise RunweldError("note-locked", "only open human notes can be dropped")
        note["status"] = "dropped"
        _write_notes_md(tdir, st)
        record_history(st, "human-gate.note.drop", f"#{args.n}")
    return WorkflowResult(data=note, lines=[f"Dropped note #{args.n}."])


def human_gate_accept(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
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
        acceptance = {
            "by": by,
            "words": words,
            "head": cur_head,
            "page_at": page["at"],
            "page_revision": cur_page_rev,
            "at": utc_now(),
        }
        st["human_gate"]["acceptance"] = acceptance
        transition(st, "finish", action="human-gate.accept", detail=f"by {by}")
    return WorkflowResult(
        data={"id": tid, "stage": "finish", "acceptance": acceptance},
        lines=[f"Accepted `{tid}` by {by}. Next stage: `finish` (`runweld finish apply {tid}`)."],
    )
