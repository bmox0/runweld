"""Final Report evidence capture, fact freezing, deterministic cancellation, and atomic publication (Layer 2)."""

from __future__ import annotations

import base64
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

from runweld.core.final_report import (
    CANONICAL_SECTION_IDS,
    FINAL_REPORT_FILENAME,
    MAX_IMAGE_BYTES,
    assemble_final_report,
    detect_image_mime,
    sanitize_text,
    validate_final_report,
)
from runweld.core.io import atomic_write_json, read_direct_bytes, read_direct_bytes_bounded
from runweld.core.models import TaskRef, state_dir
from runweld.core.phase_graph import phase_dependencies
from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.factory.config import factory_retention_days
from runweld.git_ops.verify import current_branch, git, head_sha
from runweld.state import db
from runweld.state.store import task_worktree_path
from runweld.workflow.report import (
    _parse_iso_utc,
    prune_expired_ephemeral_files,
    write_task_report,
)

_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SUPPORTED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_UNSUPPORTED_IMAGE_EXTS = frozenset({".svg", ".gif", ".bmp", ".ico", ".tif", ".tiff", ".avif", ".heic", ".heif"})
_ALL_IMAGE_EXTS = _SUPPORTED_IMAGE_EXTS | _UNSUPPORTED_IMAGE_EXTS
_PROTOTYPE_EXTS = frozenset({".html", ".htm"})
_LOG_EXTS = frozenset({".log", ".txt", ".out", ".json"})


def task_forbidden_roots(task_ref: TaskRef, st: dict[str, Any]) -> list[str]:
    """Return host-local path roots that must never appear in portable report content."""
    roots: list[str] = []
    raw_roots = [
        task_ref.task_dir,
        task_ref.worktree,
        task_ref.project.checkout,
        task_ref.project.factory.root,
        state_dir(),
    ]
    for p in raw_roots:
        for variant in (str(p), str(p.resolve())):
            if variant and variant not in roots:
                roots.append(variant)
    if isinstance(st.get("worktree"), str) and st["worktree"].strip():
        wt_str = st["worktree"].strip()
        if wt_str not in roots:
            roots.append(wt_str)
    return roots


def _rebase_without_resolving_tail(path: Path, bases: list[Path]) -> Path:
    """Resolve only a trusted root prefix (e.g. macOS `/var` -> `/private/var`) without following tail symlinks."""
    if not path.is_absolute():
        return path
    path_str = str(path)
    for base in bases:
        for base_variant in (str(base), str(base.resolve())):
            prefix = base_variant.rstrip("/")
            if path_str == prefix:
                return base.resolve()
            if path_str.startswith(prefix + "/"):
                rel = path_str[len(prefix) + 1 :]
                return base.resolve() / rel
    # Fall back to resolving existing non-symlink parent prefix if needed
    parent_resolved = path.parent.resolve() if not path.parent.is_symlink() and path.parent.exists() else path.parent
    return parent_resolved / path.name


def _has_symlink_component_under(path: Path, root: Path) -> bool:
    """Return True if `path` or any component between `root` and `path` is a symlink."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return path.is_symlink()
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _is_prototype_path(path: Path, task_dir: Path) -> bool:
    if path.suffix.lower() in _PROTOTYPE_EXTS:
        return True
    resolved_task = task_dir.resolve()
    for proto_root in (resolved_task / "prototype", resolved_task / "artifacts" / "prototypes"):
        try:
            path.relative_to(proto_root)
            return True
        except ValueError:
            continue
    return False


def _unavailable_candidate(
    *,
    candidate_id: str,
    name: str,
    source_case: str | None,
    reason: str,
    forbidden_roots: list[str],
) -> dict[str, Any]:
    return {
        "id": candidate_id,
        "name": sanitize_text(name, forbidden_roots=forbidden_roots) or "image",
        "status": "unavailable",
        "source_case": source_case,
        "unavailable_reason": sanitize_text(reason, forbidden_roots=forbidden_roots),
        "mime_type": None,
        "size_bytes": None,
        "sha256": None,
        "data_base64": None,
        "data_bytes": None,
    }


def _inspect_image_candidate(
    raw_path: Path,
    *,
    candidate_id: str,
    source_case: str | None,
    trusted_bases: list[Path],
    forbidden_roots: list[str],
) -> dict[str, Any]:
    """Inspect a candidate image file using bounded direct reads, rejecting symlinks, oversized or corrupt data."""
    name = sanitize_text(raw_path.name or "image", forbidden_roots=forbidden_roots) or "image"
    path = _rebase_without_resolving_tail(raw_path, trusted_bases)

    # Check symlink explicitly (handles dangling symlinks too)
    if path.is_symlink() or any(_has_symlink_component_under(path, b.resolve()) for b in trusted_bases):
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason="symlink image paths are not allowed",
            forbidden_roots=forbidden_roots,
        )

    ext = path.suffix.lower()
    if ext in _UNSUPPORTED_IMAGE_EXTS:
        if not path.exists():
            return _unavailable_candidate(
                candidate_id=candidate_id,
                name=name,
                source_case=source_case,
                reason="source image file is missing",
                forbidden_roots=forbidden_roots,
            )
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason=f"unsupported image format `{ext}` (only PNG, JPEG, and WebP are supported)",
            forbidden_roots=forbidden_roots,
        )

    try:
        raw = read_direct_bytes_bounded(path, max_bytes=MAX_IMAGE_BYTES)
    except RunweldError as exc:
        if exc.code == "file-too-large":
            return _unavailable_candidate(
                candidate_id=candidate_id,
                name=name,
                source_case=source_case,
                reason=f"image exceeds 3 MiB limit ({MAX_IMAGE_BYTES} bytes)",
                forbidden_roots=forbidden_roots,
            )
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason=str(exc.message),
            forbidden_roots=forbidden_roots,
        )
    except FileNotFoundError:
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason="source image file is missing",
            forbidden_roots=forbidden_roots,
        )
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1), errno.ENOTDIR):
            reason = "symlink image paths are not allowed"
        elif exc.errno == errno.ENOENT:
            reason = "source image file is missing"
        else:
            reason = f"source image could not be read ({exc.strerror or 'I/O error'})"
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason=reason,
            forbidden_roots=forbidden_roots,
        )

    if not raw:
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason="source image file is empty",
            forbidden_roots=forbidden_roots,
        )

    mime = detect_image_mime(raw)
    if mime is None:
        return _unavailable_candidate(
            candidate_id=candidate_id,
            name=name,
            source_case=source_case,
            reason="corrupt or unsupported image data (expected PNG, JPEG, or WebP)",
            forbidden_roots=forbidden_roots,
        )

    return {
        "id": candidate_id,
        "name": name,
        "status": "available",
        "source_case": source_case,
        "unavailable_reason": None,
        "mime_type": mime,
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "data_base64": base64.b64encode(raw).decode("ascii"),
        "data_bytes": raw,
    }


def _safe_worktree_head(task_ref: TaskRef, state: dict[str, Any]) -> str | None:
    """Best-effort read of the task worktree's current HEAD if on the task branch."""
    try:
        tree = task_worktree_path(task_ref, state)
        if not tree.is_dir():
            return None
        branch = state.get("branch")
        if branch and current_branch(tree) != branch:
            return None
        return head_sha(tree)
    except (RunweldError, OSError):
        return None


def _resolve_applicable_review_cycle(
    state: dict[str, Any],
    worktree_head: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return `(applicable_cycle, reviewed_head)` accounting for landing rewrites and subsequent rounds.

    Never carries forward a cycle superseded by an open or later feedback round.
    """
    review_obj = state.get("review") if isinstance(state.get("review"), dict) else {}
    cycles = [c for c in (review_obj.get("cycles") or []) if isinstance(c, dict)]
    if not cycles:
        return None, None

    rounds = [r for r in (state.get("rounds") or []) if isinstance(r, dict)]
    if any(r.get("status") != "done" for r in rounds):
        return None, None

    last_cycle = cycles[-1]
    if rounds:
        last_round_n = max(int(r.get("n") or 0) for r in rounds)
        cycle_round = last_cycle.get("round")
        if cycle_round is None or int(cycle_round) < last_round_n:
            return None, None

    cycle_head = last_cycle.get("head") if isinstance(last_cycle.get("head"), str) else None
    cycle_id = last_cycle.get("id")

    # Account for landing rewrite: judge.land.verified rewrites HEAD from backup/verdict HEAD to landed HEAD.
    judge_obj = state.get("judge") if isinstance(state.get("judge"), dict) else {}
    land_obj = judge_obj.get("land") if isinstance(judge_obj.get("land"), dict) else {}
    land_verified = land_obj.get("verified") if isinstance(land_obj.get("verified"), dict) else None
    land_recorded = land_obj.get("recorded") if isinstance(land_obj.get("recorded"), dict) else None
    backups = [b for b in (land_obj.get("backups") or []) if isinstance(b, dict)]

    landed_head = land_verified.get("head") if isinstance(land_verified, dict) else None
    reviewed_head_from_land: str | None = None
    if landed_head and isinstance(landed_head, str):
        backup_branch = land_verified.get("backup_branch")
        matching_backup = next(
            (b for b in reversed(backups) if b.get("branch") == backup_branch and b.get("cycle") == cycle_id),
            None,
        )
        if matching_backup is not None:
            reviewed_head_from_land = matching_backup.get("verdict_head") or matching_backup.get("head")
        elif (
            isinstance(land_recorded, dict)
            and land_recorded.get("head") == landed_head
            and isinstance(land_recorded.get("backup_head"), str)
        ):
            reviewed_head_from_land = land_recorded["backup_head"]

    if reviewed_head_from_land:
        # If worktree moved past the landed HEAD, do not treat old review as matching new unreviewed commits.
        if worktree_head and worktree_head not in (landed_head, reviewed_head_from_land):
            return last_cycle, worktree_head
        return last_cycle, reviewed_head_from_land

    if worktree_head and cycle_head and worktree_head != cycle_head:
        return last_cycle, worktree_head

    return last_cycle, cycle_head or worktree_head


def _numbered_phases(raw_phases: Any) -> list[tuple[int, dict[str, Any]]]:
    if not isinstance(raw_phases, list):
        return []
    phases = []
    for phase in raw_phases:
        if not isinstance(phase, dict):
            continue
        try:
            number = int(phase.get("n") or 0)
        except (TypeError, ValueError, OverflowError):
            number = 0
        phases.append((number, phase))
    return sorted(phases, key=lambda item: item[0])


def _collect_commits_for_snapshot(
    task_ref: TaskRef,
    state: dict[str, Any],
    *,
    worktree_head: str | None,
    forbidden_roots: list[str],
) -> list[dict[str, Any]]:
    """Collect recorded commits (with subjects and phase attribution) before branch deletion."""
    plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}

    phase_by_sha: dict[str, int] = {}
    fallback_shas: list[str] = []
    for ph_n, ph in _numbered_phases(plan.get("phases")):
        rep = ph.get("report") if isinstance(ph.get("report"), dict) else None
        if not rep:
            continue
        for raw_sha in rep.get("commits") or []:
            if isinstance(raw_sha, str) and _HEX_SHA_RE.match(raw_sha.strip()):
                sha = raw_sha.strip()
                if ph_n >= 1 and sha not in phase_by_sha:
                    phase_by_sha[sha] = ph_n
                if sha not in fallback_shas:
                    fallback_shas.append(sha)

    review_obj = state.get("review") if isinstance(state.get("review"), dict) else {}
    for cyc in review_obj.get("cycles") or []:
        if not isinstance(cyc, dict):
            continue
        for fx in cyc.get("fixes") or []:
            rep = fx.get("report") if isinstance(fx, dict) and isinstance(fx.get("report"), dict) else None
            if rep:
                for raw_sha in rep.get("commits") or []:
                    if isinstance(raw_sha, str) and _HEX_SHA_RE.match(raw_sha.strip()) and raw_sha.strip() not in fallback_shas:
                        fallback_shas.append(raw_sha.strip())

    for rnd in state.get("rounds") or []:
        rep = rnd.get("report") if isinstance(rnd, dict) and isinstance(rnd.get("report"), dict) else None
        if rep:
            for raw_sha in rep.get("commits") or []:
                if isinstance(raw_sha, str) and _HEX_SHA_RE.match(raw_sha.strip()) and raw_sha.strip() not in fallback_shas:
                    fallback_shas.append(raw_sha.strip())

    # Determine tip commit to inspect `base..tip` via Git while still available
    base_sha = state.get("base") if isinstance(state.get("base"), str) else None
    land_v = ((state.get("judge") or {}).get("land") or {}).get("verified")
    acc = (state.get("human_gate") or {}).get("acceptance")
    fin = state.get("finish") if isinstance(state.get("finish"), dict) else {}

    tip_candidates = [
        land_v.get("head") if isinstance(land_v, dict) else None,
        acc.get("head") if isinstance(acc, dict) else None,
        worktree_head,
        fin.get("merged_commit"),
    ]
    tip_sha = next((t.strip() for t in tip_candidates if isinstance(t, str) and _HEX_SHA_RE.match(t.strip())), None)

    git_cwd = task_ref.worktree if task_ref.worktree.is_dir() else task_ref.project.checkout
    commits: list[dict[str, Any]] = []
    if base_sha and tip_sha and base_sha != tip_sha and git_cwd.is_dir():
        try:
            proc = git("log", "--reverse", "--format=%H\x1f%s", f"{base_sha}..{tip_sha}", cwd=git_cwd, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                for line in proc.stdout.splitlines():
                    if "\x1f" not in line:
                        continue
                    sha, subj = line.split("\x1f", 1)
                    sha = sha.strip()
                    if not _HEX_SHA_RE.match(sha):
                        continue
                    clean_subj = sanitize_text(subj.strip(), forbidden_roots=forbidden_roots) or f"Commit {sha[:12]}"
                    commits.append(
                        {
                            "sha": sha,
                            "subject": clean_subj,
                            "phase_id": phase_by_sha.get(sha),
                        }
                    )
        except (RunweldError, OSError):
            commits = []

    if not commits and fallback_shas:
        for sha in fallback_shas:
            subj = f"Commit {sha[:12]}"
            if git_cwd.is_dir():
                try:
                    proc = git("show", "-s", "--format=%s", sha, cwd=git_cwd, check=False)
                    if proc.returncode == 0 and proc.stdout.strip():
                        subj = proc.stdout.strip()
                except (RunweldError, OSError):
                    pass
            clean_subj = sanitize_text(subj, forbidden_roots=forbidden_roots) or f"Commit {sha[:12]}"
            commits.append(
                {
                    "sha": sha,
                    "subject": clean_subj,
                    "phase_id": phase_by_sha.get(sha),
                }
            )
    return commits


def _collect_candidates_and_attachments(
    task_ref: TaskRef,
    state: dict[str, Any],
    *,
    applicable_cycle: dict[str, Any] | None,
    reviewed_head: str | None,
    forbidden_roots: list[str],
) -> tuple[list[dict[str, Any]], dict[int, tuple[bool, str | None]]]:
    """Capture eligible screenshot candidates and per-case attachment availability before cleanup."""
    if applicable_cycle is None or not reviewed_head:
        return [], {}

    trusted_bases = [task_ref.task_dir, task_ref.worktree, task_ref.project.checkout]
    cycle_id = applicable_cycle.get("id")
    results = [
        r
        for r in (applicable_cycle.get("results") or [])
        if isinstance(r, dict)
        and r.get("head") == reviewed_head
        and (r.get("cycle") is None or r.get("cycle") == cycle_id)
    ]

    # Latest record per (case_n, width) at reviewed_head so re-runs at the same width supersede old captures
    # while distinct widths for the same case are all preserved.
    latest_by_case_width: dict[tuple[int, Any], dict[str, Any]] = {}
    for rec in results:
        case_n = rec.get("case")
        if not isinstance(case_n, int):
            continue
        latest_by_case_width[(case_n, rec.get("width"))] = rec

    candidates: list[dict[str, Any]] = []
    case_attachments: dict[int, tuple[bool, str | None]] = {}
    admitted_paths: set[str] = set()
    used_ids: set[str] = set()

    def _unique_id(base_id: str) -> str:
        cid = base_id
        idx = 2
        while cid in used_ids:
            cid = f"{base_id}-{idx}"
            idx += 1
        used_ids.add(cid)
        return cid

    for (case_n, _width), rec in sorted(latest_by_case_width.items(), key=lambda kv: (kv[0][0], str(kv[0][1] or ""))):
        raw_cap = rec.get("capture")
        if not isinstance(raw_cap, str) or not raw_cap.strip():
            continue
        cap_path = Path(raw_cap.strip())
        if not cap_path.is_absolute():
            cap_path = task_ref.task_dir / "artifacts" / cap_path
        rebased = _rebase_without_resolving_tail(cap_path, trusted_bases)

        if _is_prototype_path(rebased, task_ref.task_dir):
            continue

        ext = rebased.suffix.lower()
        if ext in _LOG_EXTS and ext not in _ALL_IMAGE_EXTS:
            # Non-image capture (e.g., .log): check existence for attachment_unavailable flag only.
            if rebased.is_symlink() or not rebased.is_file():
                case_attachments[case_n] = (True, "capture file is missing")
            else:
                case_attachments.setdefault(case_n, (False, None))
            continue

        cid = _unique_id(f"case-{case_n}")
        cand = _inspect_image_candidate(
            rebased,
            candidate_id=cid,
            source_case=str(case_n),
            trusted_bases=trusted_bases,
            forbidden_roots=forbidden_roots,
        )
        candidates.append(cand)
        admitted_paths.add(os.path.normpath(str(rebased)))
        if cand["status"] == "unavailable":
            case_attachments[case_n] = (True, cand["unavailable_reason"])
        else:
            case_attachments.setdefault(case_n, (False, None))

    # Standalone final image artifacts under <task_dir>/artifacts/final/<reviewed-head>/
    resolved_task_dir = task_ref.task_dir.resolve()
    artifacts_dir = resolved_task_dir / "artifacts"
    final_root = artifacts_dir / "final"
    final_head_dir = final_root / reviewed_head

    if (
        not artifacts_dir.is_symlink()
        and not final_root.is_symlink()
        and not final_head_dir.is_symlink()
        and final_head_dir.is_dir()
    ):
        entries: list[Path] = []
        # Walk manually without following symlinked subdirectories.
        stack: list[Path] = [final_head_dir]
        while stack:
            cur_dir = stack.pop()
            try:
                children = sorted(cur_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for child in children:
                if child.name.startswith("."):
                    continue
                if child.is_symlink():
                    entries.append(child)
                elif child.is_dir():
                    stack.append(child)
                elif child.is_file():
                    entries.append(child)

        entries.sort(key=lambda p: p.relative_to(final_head_dir).as_posix())
        final_seq = 0
        for entry in entries:
            if os.path.normpath(str(entry)) in admitted_paths:
                continue
            if _is_prototype_path(entry, task_ref.task_dir):
                continue
            ext = entry.suffix.lower()
            if not entry.is_symlink() and ext not in _ALL_IMAGE_EXTS:
                # Unrelated non-image files (e.g., notes.txt, metadata.json) are excluded.
                continue
            if entry.is_symlink() and ext and ext not in _ALL_IMAGE_EXTS:
                continue
            final_seq += 1
            cid = _unique_id(f"final-{final_seq}")
            cand = _inspect_image_candidate(
                entry,
                candidate_id=cid,
                source_case=None,
                trusted_bases=trusted_bases,
                forbidden_roots=forbidden_roots,
            )
            candidates.append(cand)
            admitted_paths.add(os.path.normpath(str(entry)))

    return candidates, case_attachments


def snapshot_evidence_before_cleanup(
    task_ref: TaskRef,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Capture commits, applicable cycle, and candidate image bytes before destructive cleanup.

    Never raises so a preparation error cannot abort a confirmed merge.
    """
    forbidden_roots = task_forbidden_roots(task_ref, state)
    try:
        wt_head = _safe_worktree_head(task_ref, state)
        applicable_cycle, reviewed_head = _resolve_applicable_review_cycle(state, wt_head)
        commits = _collect_commits_for_snapshot(
            task_ref,
            state,
            worktree_head=wt_head,
            forbidden_roots=forbidden_roots,
        )
        candidates, case_attachments = _collect_candidates_and_attachments(
            task_ref,
            state,
            applicable_cycle=applicable_cycle,
            reviewed_head=reviewed_head,
            forbidden_roots=forbidden_roots,
        )
        return {
            "ok": True,
            "error": None,
            "worktree_head": wt_head,
            "applicable_cycle_id": applicable_cycle.get("id") if isinstance(applicable_cycle, dict) else None,
            "reviewed_head": reviewed_head,
            "commits": commits,
            "candidates": candidates,
            "case_attachments": case_attachments,
        }
    except Exception as exc:  # noqa: BLE001 — isolated from closure
        return {
            "ok": False,
            "error": sanitize_text(f"evidence snapshot failed: {exc}", forbidden_roots=forbidden_roots),
            "worktree_head": None,
            "applicable_cycle_id": None,
            "reviewed_head": None,
            "commits": [],
            "candidates": [],
            "case_attachments": {},
        }


def _build_integration_facts(
    state: dict[str, Any],
    *,
    forbidden_roots: list[str],
) -> dict[str, Any]:
    status = str(state.get("status") or "cancelled")
    fin_state = state.get("finish") if isinstance(state.get("finish"), dict) else {}
    fin_cfg = ((state.get("run") or {}).get("finish") or {}) if isinstance(state.get("run"), dict) else {}
    branch = state.get("branch") if isinstance(state.get("branch"), str) and state["branch"].strip() else None
    req_url = fin_state.get("request_url")
    req_url_clean = req_url.strip() if isinstance(req_url, str) and req_url.strip().startswith(("http://", "https://")) else None

    if status == "merged":
        merged_commit = fin_state.get("merged_commit")
        if isinstance(merged_commit, str) and _HEX_SHA_RE.match(merged_commit.strip()):
            merge_sha: str | None = merged_commit.strip()
            merge_sha_known = True
        else:
            merge_sha = None
            merge_sha_known = False

        raw_pending = fin_state.get("cleanup_pending")
        if isinstance(raw_pending, list):
            cleanup_pending = [
                sanitize_text(str(item).strip(), forbidden_roots=forbidden_roots)
                for item in raw_pending
                if str(item).strip()
            ]
            cleanup_status = "pending" if cleanup_pending else "completed"
        else:
            cleanup_pending = []
            cleanup_status = "unknown"

        acc = (state.get("human_gate") or {}).get("acceptance") if isinstance(state.get("human_gate"), dict) else None
        accepted_by = (
            sanitize_text(str(acc["by"]).strip(), forbidden_roots=forbidden_roots)
            if isinstance(acc, dict) and isinstance(acc.get("by"), str) and acc["by"].strip()
            else None
        )
        return {
            "outcome": "merged",
            "at": fin_state.get("merged_at") or utc_now(),
            "stage": str(state.get("stage") or "finish"),
            "mode": str(fin_cfg.get("how") or "ff-only"),
            "target": str(fin_cfg.get("target") or "main"),
            "branch": branch,
            "merge_sha": merge_sha,
            "merge_sha_known": merge_sha_known,
            "request_url": req_url_clean,
            "cleanup_status": cleanup_status,
            "cleanup_pending": cleanup_pending,
            "by": accepted_by,
            "reason": None,
        }

    outcome_rec = state.get("outcome") if isinstance(state.get("outcome"), dict) else {}
    outcome_kind = status if status in ("completed", "cancelled") else "cancelled"
    raw_by = outcome_rec.get("by")
    raw_reason = outcome_rec.get("reason")
    return {
        "outcome": outcome_kind,
        "at": outcome_rec.get("at") or utc_now(),
        "stage": str(outcome_rec.get("stage") or state.get("stage") or "unknown"),
        "mode": None,
        "target": None,
        "branch": branch,
        "merge_sha": None,
        "merge_sha_known": False,
        "request_url": req_url_clean,
        "cleanup_status": "not_applicable",
        "cleanup_pending": [],
        "by": sanitize_text(str(raw_by).strip(), forbidden_roots=forbidden_roots) if isinstance(raw_by, str) and raw_by.strip() else None,
        "reason": sanitize_text(str(raw_reason).strip(), forbidden_roots=forbidden_roots) if isinstance(raw_reason, str) and raw_reason.strip() else None,
    }


def _build_stats_facts(
    state: dict[str, Any],
    *,
    attempts: list[dict[str, Any]],
    closed_at: str | None,
    forbidden_roots: list[str],
) -> dict[str, Any]:
    """Freeze elapsed time, summed agent time, models, tokens (cached separate from total), and counts."""
    run_attempts = [
        a for a in attempts
        if isinstance(a, dict) and str(a.get("role") or "").strip().lower() != "reporter"
    ]

    created_dt = _parse_iso_utc(state.get("created_at"))
    closed_dt = _parse_iso_utc(closed_at)
    elapsed_seconds: float | None = None
    if created_dt is not None and closed_dt is not None:
        elapsed_seconds = round(max(0.0, (closed_dt - created_dt).total_seconds()), 3)

    agent_seconds = 0.0
    in_tok = 0
    cached_tok = 0
    out_tok = 0
    models: list[str] = []

    for att in run_attempts:
        start = _parse_iso_utc(att.get("started_at"))
        end = _parse_iso_utc(att.get("ended_at"))
        if start is not None and end is not None:
            agent_seconds += max(0.0, (end - start).total_seconds())
        in_tok += max(0, int(att.get("input_tokens") or 0))
        cached_tok += max(0, int(att.get("cached_tokens") or 0))
        out_tok += max(0, int(att.get("output_tokens") or 0))

        parts = [str(p).strip() for p in (att.get("provider"), att.get("model"), att.get("effort")) if p and str(p).strip()]
        if parts:
            label = sanitize_text(" / ".join(parts), forbidden_roots=forbidden_roots)
            if label and label not in models:
                models.append(label)

    plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}
    review_obj = state.get("review") if isinstance(state.get("review"), dict) else {}
    phases = plan.get("phases") if isinstance(plan.get("phases"), list) else []
    cycles = review_obj.get("cycles") if isinstance(review_obj.get("cycles"), list) else []
    rounds = state.get("rounds") if isinstance(state.get("rounds"), list) else []

    return {
        "elapsed_seconds": elapsed_seconds,
        "agent_seconds": round(agent_seconds, 3),
        "tokens": {
            "input": in_tok,
            "cached": cached_tok,
            "output": out_tok,
            "total": in_tok + out_tok,
        },
        "counts": {
            "phases": len(phases),
            "cycles": len(cycles),
            "rounds": len(rounds),
            "attempts": len(run_attempts),
        },
        "models": models,
    }


def build_recorded_facts(
    task_ref: TaskRef,
    state: dict[str, Any],
    *,
    attempts: list[dict[str, Any]] | None = None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive deterministic, host-path-free `recorded_facts` from task records and pre-cleanup snapshot."""
    forbidden_roots = task_forbidden_roots(task_ref, state)
    resolved_attempts = db.list_attempts(task_ref.pk) if attempts is None else list(attempts)

    snap = snapshot if snapshot is not None else snapshot_evidence_before_cleanup(task_ref, state)

    # 1. Goal (preserving original language, local paths stripped)
    raw_goal = str(state.get("goal") or "").strip()
    goal = sanitize_text(raw_goal, forbidden_roots=forbidden_roots) if raw_goal else "(no goal recorded)"

    # 2. Phases
    plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}
    raw_phases = plan.get("phases")
    dependencies, _ = phase_dependencies(raw_phases, id_key="n")
    phases_out: list[dict[str, Any]] = []
    for ph_n, ph in _numbered_phases(raw_phases):
        if ph_n < 1:
            continue
        title = sanitize_text(str(ph.get("title") or f"Phase {ph_n}").strip(), forbidden_roots=forbidden_roots) or f"Phase {ph_n}"
        ph_status = str(ph.get("status") or "waiting").strip() or "waiting"
        rep = ph.get("report") if isinstance(ph.get("report"), dict) else None
        became = rep.get("became") if rep else None
        summary = sanitize_text(str(became).strip(), forbidden_roots=forbidden_roots) if isinstance(became, str) and became.strip() else None
        ph_commits = [
            c.strip()
            for c in ((rep.get("commits") or []) if rep else [])
            if isinstance(c, str) and _HEX_SHA_RE.match(c.strip())
        ]
        phase_fact = {
            "id": ph_n,
            "title": title,
            "status": ph_status,
            "summary": summary,
            "commits": ph_commits,
        }
        if dependencies is not None:
            phase_fact["waits"] = dependencies[ph_n]
        phases_out.append(phase_fact)

    # 3. Commits
    commits_out = list(snap.get("commits") or [])

    # 4. Decisions
    decisions_out: list[dict[str, Any]] = []
    for dec in state.get("decisions") or []:
        if not isinstance(dec, dict):
            continue
        q = sanitize_text(str(dec.get("question") or "").strip(), forbidden_roots=forbidden_roots)
        ans = sanitize_text(str(dec.get("answer") or "").strip(), forbidden_roots=forbidden_roots)
        if not q or not ans:
            continue
        why_raw = dec.get("why")
        src_raw = dec.get("source")
        decisions_out.append(
            {
                "question": q,
                "answer": ans,
                "why": sanitize_text(str(why_raw).strip(), forbidden_roots=forbidden_roots) if isinstance(why_raw, str) and why_raw.strip() else None,
                "source": sanitize_text(str(src_raw).strip(), forbidden_roots=forbidden_roots) if isinstance(src_raw, str) and src_raw.strip() else None,
            }
        )

    # 5. Rounds
    notes = [n for n in (state.get("notes") or []) if isinstance(n, dict)]
    notes_by_n = {n.get("n"): n for n in notes if n.get("n") is not None}
    rounds_out: list[dict[str, Any]] = []
    for rnd in state.get("rounds") or []:
        if not isinstance(rnd, dict):
            continue
        rn = int(rnd.get("n") or 0)
        if rn < 1:
            continue
        rsource = str(rnd.get("kind") or "human").strip() or "human"
        rstatus = str(rnd.get("status") or "open").strip() or "open"
        rep = rnd.get("report") if isinstance(rnd.get("report"), dict) else {}
        summary_parts: list[str] = []
        if isinstance(rep.get("became"), str) and rep["became"].strip():
            summary_parts.append(rep["became"].strip())
        elif isinstance(rnd.get("conflict"), str) and rnd["conflict"].strip():
            summary_parts.append(f"Conflict: {rnd['conflict'].strip()}")
        else:
            for nn in rnd.get("notes") or []:
                note = notes_by_n.get(nn)
                if note and isinstance(note.get("text"), str) and note["text"].strip():
                    summary_parts.append(note["text"].strip())
        rsummary = sanitize_text("; ".join(summary_parts), forbidden_roots=forbidden_roots) if summary_parts else f"Round {rn} ({rsource}, {rstatus})"
        rounds_out.append(
            {
                "id": rn,
                "source": rsource,
                "status": rstatus,
                "summary": rsummary,
            }
        )

    # 6. Commands & Done cases matched to the applicable cycle & reviewed HEAD
    review_obj = state.get("review") if isinstance(state.get("review"), dict) else {}
    cycles = [c for c in (review_obj.get("cycles") or []) if isinstance(c, dict)]
    app_cycle_id = snap.get("applicable_cycle_id")
    reviewed_head = snap.get("reviewed_head")
    applicable_cycle = next((c for c in cycles if c.get("id") == app_cycle_id), None) if app_cycle_id is not None else None

    checks_cfg = ((state.get("run") or {}).get("checks") or {}) if isinstance(state.get("run"), dict) else {}
    full_cmds = [str(c) for c in (checks_cfg.get("full") or []) if isinstance(c, str) and c.strip()]
    req_cmds = [str(c) for c in (checks_cfg.get("required") or []) if isinstance(c, str) and c.strip()]
    full_set = set(full_cmds)
    req_set = set(req_cmds)
    union_cmds = list(dict.fromkeys([*full_cmds, *req_cmds]))

    latest_checks: dict[str, dict[str, Any]] = {}
    if applicable_cycle is not None and reviewed_head:
        for rec in applicable_cycle.get("checks") or []:
            if isinstance(rec, dict) and rec.get("head") == reviewed_head and isinstance(rec.get("cmd"), str):
                latest_checks[rec["cmd"]] = rec

    commands_out: list[dict[str, Any]] = []
    for cmd in union_cmds:
        rec = latest_checks.get(cmd)
        if rec is not None and isinstance(rec.get("exit_code"), int):
            code = int(rec["exit_code"])
            commands_out.append(
                {
                    "command": sanitize_text(cmd, forbidden_roots=forbidden_roots),
                    "in_full": cmd in full_set,
                    "in_required": cmd in req_set,
                    "status": "passed" if code == 0 else "failed",
                    "exit_code": code,
                    "detail": f"exit {code}" if code != 0 else None,
                }
            )
        else:
            commands_out.append(
                {
                    "command": sanitize_text(cmd, forbidden_roots=forbidden_roots),
                    "in_full": cmd in full_set,
                    "in_required": cmd in req_set,
                    "status": "not_run",
                    "exit_code": None,
                    "detail": None,
                }
            )

    latest_results: dict[int, dict[str, Any]] = {}
    if applicable_cycle is not None and reviewed_head:
        for rec in applicable_cycle.get("results") or []:
            if (
                isinstance(rec, dict)
                and rec.get("head") == reviewed_head
                and (rec.get("cycle") is None or rec.get("cycle") == applicable_cycle.get("id"))
                and isinstance(rec.get("case"), int)
            ):
                latest_results[rec["case"]] = rec

    case_attachments: dict[int, tuple[bool, str | None]] = snap.get("case_attachments") or {}
    done_cases_out: list[dict[str, Any]] = []
    for dc in plan.get("done_cases") or []:
        if not isinstance(dc, dict) or not isinstance(dc.get("n"), int):
            continue
        case_n = int(dc["n"])
        label = sanitize_text(str(dc.get("text") or f"Done case #{case_n}").strip(), forbidden_roots=forbidden_roots) or f"Done case #{case_n}"
        rec = latest_results.get(case_n)
        att_unavail, att_note = case_attachments.get(case_n, (False, None))
        if rec is not None:
            raw_out = str(rec.get("outcome") or "not-reached")
            mapped_status = "not_reached" if raw_out == "not-reached" else raw_out
            if mapped_status not in ("passed", "failed", "not_reached"):
                mapped_status = "not_run"
            raw_detail = rec.get("detail")
            detail = sanitize_text(str(raw_detail).strip(), forbidden_roots=forbidden_roots) if isinstance(raw_detail, str) and raw_detail.strip() else None
            if mapped_status == "not_reached" and not detail:
                detail = "not reached during verification"
            done_cases_out.append(
                {
                    "id": str(case_n),
                    "label": label,
                    "status": mapped_status,
                    "detail": detail,
                    "attachment_unavailable": bool(att_unavail),
                    "attachment_note": sanitize_text(att_note, forbidden_roots=forbidden_roots) if isinstance(att_note, str) and att_note.strip() else None,
                }
            )
        else:
            done_cases_out.append(
                {
                    "id": str(case_n),
                    "label": label,
                    "status": "not_run",
                    "detail": "manual check" if dc.get("manual") else None,
                    "attachment_unavailable": False,
                    "attachment_note": None,
                }
            )

    # 7. Limitations (unreached Done cases + deferred judge items + deferred human items)
    limitations_out: list[dict[str, Any]] = []
    seen_lims: set[tuple[str, str, str, str | None]] = set()

    def _add_lim(kind: str, title: str, detail: str, source: str | None) -> None:
        t = sanitize_text(title.strip(), forbidden_roots=forbidden_roots)
        d = sanitize_text(detail.strip(), forbidden_roots=forbidden_roots)
        s = sanitize_text(source.strip(), forbidden_roots=forbidden_roots) if isinstance(source, str) and source.strip() else None
        if not t or not d:
            return
        key = (kind, t, d, s)
        if key not in seen_lims:
            seen_lims.add(key)
            limitations_out.append({"kind": kind, "title": t, "detail": d, "source": s})

    for dc in done_cases_out:
        if dc["status"] == "not_reached":
            _add_lim(
                "unreached_case",
                f"Done case #{dc['id']} not reached: {dc['label']}",
                dc["detail"] or "not reached during verification",
                dc["id"],
            )

    judge_obj = state.get("judge") if isinstance(state.get("judge"), dict) else {}
    verdicts = [v for v in (judge_obj.get("verdicts") or []) if isinstance(v, dict)]
    relevant_verdicts = (
        [v for v in verdicts if v.get("cycle") == app_cycle_id]
        if app_cycle_id is not None
        else verdicts[-1:]
    )
    for verdict in relevant_verdicts:
        for dec in verdict.get("decisions") or []:
            if isinstance(dec, dict) and dec.get("action") == "let-through":
                _add_lim(
                    "deferred_item",
                    f"Judge let-through: {dec.get('id') or 'item'}",
                    str(dec.get("reason") or "deferred by judge"),
                    "judge",
                )
        if verdict.get("stopped") and verdict.get("stop_reason"):
            _add_lim(
                "deferred_item",
                "Judge round cap reached",
                str(verdict["stop_reason"]),
                "judge",
            )

    pq = judge_obj.get("pending_question")
    if isinstance(pq, dict) and pq.get("text") and not pq.get("answer"):
        _add_lim("deferred_item", "Unanswered judge question", str(pq["text"]), "judge")

    land_v = (judge_obj.get("land") or {}).get("verified") if isinstance(judge_obj.get("land"), dict) else None
    if isinstance(land_v, dict) and isinstance(land_v.get("diff_accepted_note"), str) and land_v["diff_accepted_note"].strip():
        _add_lim("caveat", "Accepted landing tree diff", land_v["diff_accepted_note"], "judge")

    for note in notes:
        nstatus = str(note.get("status") or "")
        if nstatus in ("task", "open") and isinstance(note.get("text"), str) and note["text"].strip():
            _add_lim(
                "deferred_item",
                f"Deferred note #{note.get('n')} ({note.get('cause') or 'note'})",
                note["text"],
                str(note.get("author") or "human"),
            )

    # 8. Integration
    integration_out = _build_integration_facts(state, forbidden_roots=forbidden_roots)

    # 9. Stats
    stats_out = _build_stats_facts(
        state,
        attempts=resolved_attempts,
        closed_at=integration_out.get("at"),
        forbidden_roots=forbidden_roots,
    )

    return {
        "goal": goal,
        "phases": phases_out,
        "commits": commits_out,
        "decisions": decisions_out,
        "rounds": rounds_out,
        "commands": commands_out,
        "done_cases": done_cases_out,
        "limitations": limitations_out,
        "integration": integration_out,
        "stats": stats_out,
    }


def build_deterministic_cancellation_narrative(
    recorded_facts: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build strict English narrative for a deterministic `task cancel` ready report."""
    integ = recorded_facts["integration"]
    stage = integ.get("stage") or "unknown"
    by = integ.get("by")
    reason = integ.get("reason")
    at = integ.get("at")

    actor_part = f" by {by}" if by else ""
    time_part = f" at {at}" if at else ""
    summary_parts = [f"Task was cancelled at stage `{stage}`{actor_part}{time_part}."]
    if reason:
        summary_parts.append(f"Reason: {reason}.")
    summary_parts.append("No merge was performed.")

    phases = recorded_facts.get("phases") or []
    commits = recorded_facts.get("commits") or []
    if phases or commits:
        changes_narrative = (
            f"Task was cancelled before integration with {len(phases)} recorded phase(s) "
            f"and {len(commits)} recorded commit(s)."
        )
    else:
        changes_narrative = "No implementation phases or commits were recorded before cancellation."

    if candidates:
        screenshots_note = "No screenshots were selected for this deterministic cancellation report."
    else:
        screenshots_note = "No final screenshots were captured before cancellation."

    decisions = recorded_facts.get("decisions") or []
    rounds = recorded_facts.get("rounds") or []
    if decisions or rounds:
        dr_narrative = (
            f"Recorded {len(decisions)} decision(s) and {len(rounds)} follow-up round(s) "
            "before cancellation."
        )
    else:
        dr_narrative = "No decisions or follow-up rounds were recorded before cancellation."

    limitations = recorded_facts.get("limitations") or []
    if limitations:
        lim_summary = "Recorded limitations and deferred items remain from before cancellation."
    else:
        lim_summary = "Task was cancelled early; no additional limitations were recorded."

    return {
        "summary": " ".join(summary_parts),
        "scope_note": None,
        "changes_narrative": changes_narrative,
        "screenshots": [],
        "screenshots_note": screenshots_note,
        "decisions_and_rounds_narrative": dr_narrative,
        "limitations_summary": lim_summary,
        "caveats": [],
    }


def publish_final_report_document(
    task_ref: TaskRef,
    *,
    status: str,
    revision: int,
    recorded_facts: dict[str, Any],
    candidates: list[dict[str, Any]] | None = None,
    narrative: dict[str, Any] | None = None,
    mode: str | None = None,
    generated_at: str | None = None,
    error: str | None = None,
    generation_id: str = "",
    requested_at: str | None = None,
    attempt_id: int | None = None,
    forbidden_roots: list[str] | None = None,
    save_candidates: bool = False,
    mark_attempt_applied: int | None = None,
    db_file: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Atomically assemble, validate, persist SQLite metadata/facts, and write `<task>/final-report.json`.

    Serialized via `db.transaction(db_file)` (`BEGIN IMMEDIATE`) so concurrent cleanup refresh
    and late publication cannot race or revert cleanup state.
    """
    with db.transaction(db_file) as conn:
        # If publishing against an existing row (e.g. Phase 3 late publication), preserve any newer
        # cleanup state already recorded in DB so late results never revert cleanup.
        effective_facts = copy.deepcopy(recorded_facts)
        existing = db.get_final_report_record(task_ref.pk, db_file=db_file)
        if existing and not save_candidates:
            existing_integ = (existing.get("recorded_facts") or {}).get("integration")
            if isinstance(existing_integ, dict) and existing_integ.get("outcome") == "merged":
                if existing_integ.get("cleanup_status") == "completed":
                    effective_facts["integration"]["cleanup_status"] = "completed"
                    effective_facts["integration"]["cleanup_pending"] = []

        doc = assemble_final_report(
            task_id=task_ref.task_id,
            project=task_ref.project.key,
            recorded_facts=effective_facts,
            candidates=candidates,
            narrative=narrative,
            status=status,
            revision=revision,
            mode=mode,
            generated_at=generated_at,
            error=error,
            forbidden_roots=forbidden_roots,
        )

        if save_candidates and candidates is not None:
            db.save_final_report_candidates(task_ref.pk, candidates, db_file=db_file)

        meta = db.upsert_final_report_record(
            task_ref.pk,
            status=status,
            revision=revision,
            mode=mode,
            generated_at=generated_at,
            error=doc.get("error"),
            generation_id=generation_id,
            requested_at=requested_at,
            attempt_id=attempt_id,
            recorded_facts=effective_facts,
            db_file=db_file,
        )
        if mark_attempt_applied is not None:
            conn.execute(
                "UPDATE task_attempts SET applied_at = ? WHERE task_pk = ? AND id = ? AND (applied_at IS NULL OR applied_at = '')",
                (utc_now(), task_ref.pk, int(mark_attempt_applied)),
            )
        atomic_write_json(task_ref.task_dir / FINAL_REPORT_FILENAME, doc)
        return doc, meta


def request_final_report_generation(
    task_ref: TaskRef,
    state: dict[str, Any],
    *,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Durably enqueue or coalesce a final report generation request for a closed task."""
    tid = task_ref.task_id
    if state.get("status") not in ("merged", "completed", "cancelled"):
        raise RunweldError(
            "task-not-closed",
            f"task `{tid}` is `{state.get('status')}`, not closed",
            "merge, complete, or cancel the task before requesting a final report",
        )
    forbidden_roots = task_forbidden_roots(task_ref, state)
    report_path = task_ref.task_dir / FINAL_REPORT_FILENAME
    with db.transaction(db_file):
        existing = db.get_final_report_record(task_ref.pk, db_file=db_file)
        if existing is not None and existing["status"] in ("pending", "running") and existing.get("generation_id"):
            return {
                "id": tid,
                "project": task_ref.project.key,
                "path": str(report_path),
                "status": existing["status"],
                "revision": int(existing["revision"]),
                "generation_id": str(existing["generation_id"]),
                "error": existing.get("error"),
                "coalesced": True,
            }

        save_candidates = False
        candidates: list[dict[str, Any]] | None = None
        if existing is not None and isinstance(existing.get("recorded_facts"), dict) and existing["recorded_facts"]:
            recorded_facts = copy.deepcopy(existing["recorded_facts"])
            integration = recorded_facts.get("integration")
            if isinstance(integration, dict) and integration.get("outcome") == "merged":
                # Task state records cleanup even when the ready artifact fails validation.
                latest_state = db.load_task_state(task_ref.pk, db_file=db_file)
                cleanup = _build_integration_facts(latest_state, forbidden_roots=forbidden_roots)
                if cleanup["cleanup_status"] in ("pending", "completed"):
                    integration["cleanup_status"] = cleanup["cleanup_status"]
                    integration["cleanup_pending"] = cleanup["cleanup_pending"]
        else:
            snap = snapshot_evidence_before_cleanup(task_ref, state)
            candidates = list(snap.get("candidates") or [])
            recorded_facts = build_recorded_facts(task_ref, state, snapshot=snap)
            save_candidates = True

        gen_id = uuid.uuid4().hex
        new_rev = int(existing["revision"]) + 1 if existing is not None else 1
        now = utc_now()
        _doc, meta = publish_final_report_document(
            task_ref,
            status="pending",
            revision=new_rev,
            recorded_facts=recorded_facts,
            candidates=candidates,
            narrative=None,
            mode=None,
            generated_at=None,
            error=None,
            generation_id=gen_id,
            requested_at=now,
            attempt_id=None,
            forbidden_roots=forbidden_roots,
            save_candidates=save_candidates,
            db_file=db_file,
        )
        return {
            "id": tid,
            "project": task_ref.project.key,
            "path": str(report_path),
            "status": meta["status"],
            "revision": int(meta["revision"]),
            "generation_id": str(meta["generation_id"]),
            "error": meta.get("error"),
            "coalesced": False,
        }


def refresh_final_report_cleanup(
    task_ref: TaskRef,
    state: dict[str, Any],
    *,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Update recorded cleanup outcome in SQLite and `<task>/final-report.json` without enqueuing a reporter.

    Serialized via `db.transaction(db_file)` with publication. When refreshing a `ready` report,
    the transactional `db.upsert_final_report_record` call atomically coalesces Inbox outbox updates.
    """
    forbidden_roots = task_forbidden_roots(task_ref, state)
    raw_pending = (state.get("finish") or {}).get("cleanup_pending")
    cleanup_pending = [
        sanitize_text(str(item).strip(), forbidden_roots=forbidden_roots)
        for item in (raw_pending or [])
        if str(item).strip()
    ]
    cleanup_status = "pending" if cleanup_pending else "completed"

    with db.transaction(db_file):
        rec = db.get_final_report_record(task_ref.pk, db_file=db_file)
        if rec is None:
            return None

        facts = copy.deepcopy(rec.get("recorded_facts") or {})
        integ = facts.get("integration")
        if isinstance(integ, dict):
            integ["cleanup_status"] = cleanup_status
            integ["cleanup_pending"] = cleanup_pending

        new_rev = int(rec["revision"]) + 1
        report_path = task_ref.task_dir / FINAL_REPORT_FILENAME
        artifact_written = False
        if report_path.is_file() and not report_path.is_symlink():
            try:
                doc = json.loads(read_direct_bytes(report_path).decode("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, RunweldError):
                doc = None
            if isinstance(doc, dict) and doc.get("status") == rec["status"]:
                doc["revision"] = new_rev
                if doc.get("status") == "ready" and isinstance(doc.get("sections"), list) and len(doc["sections"]) == len(CANONICAL_SECTION_IDS):
                    sec_integ = doc["sections"][7]
                    if isinstance(sec_integ, dict) and sec_integ.get("id") == "integration":
                        sec_integ["cleanup_status"] = cleanup_status
                        sec_integ["cleanup_pending"] = cleanup_pending
                elif isinstance(doc.get("recorded_facts"), dict) and isinstance(doc["recorded_facts"].get("integration"), dict):
                    doc["recorded_facts"]["integration"]["cleanup_status"] = cleanup_status
                    doc["recorded_facts"]["integration"]["cleanup_pending"] = cleanup_pending

                errs = validate_final_report(
                    doc,
                    expected_facts=facts or None,
                    expected_task_id=task_ref.task_id,
                    expected_project=task_ref.project.key,
                    forbidden_roots=forbidden_roots,
                )
                if not errs:
                    atomic_write_json(report_path, doc)
                    artifact_written = True

        if rec["status"] == "ready" and not artifact_written:
            return None

        return db.upsert_final_report_record(
            task_ref.pk,
            status=rec["status"],
            revision=new_rev,
            mode=rec["mode"],
            generated_at=rec["generated_at"],
            error=rec["error"],
            generation_id=rec["generation_id"],
            requested_at=rec["requested_at"],
            attempt_id=rec["attempt_id"],
            recorded_facts=facts,
            db_file=db_file,
        )


def finalize_closed_task(
    task_ref: TaskRef,
    final_state: dict[str, Any],
    *,
    pre_cleanup_snapshot: dict[str, Any] | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Unified closure workflow for confirmed merges (`finish apply`, `finish confirm`) and early closure (`task complete`, `task cancel`).

    1. Writes deterministic technical `<task>/report.md` synchronously.
    2. Isolates final-report evidence capture, fact freezing, DB persistence, and atomic `<task>/final-report.json` publication.
    3. Runs expired ephemeral file pruning (`briefs/`, `logs/`) while preserving durable reports.
    """
    forbidden_roots = task_forbidden_roots(task_ref, final_state)
    final_report_path = task_ref.task_dir / FINAL_REPORT_FILENAME
    final_report_status: str | None = None
    final_report_revision: int | None = None
    final_report_generation_id: str | None = None
    final_report_error: str | None = None

    try:
        snap = (
            pre_cleanup_snapshot
            if pre_cleanup_snapshot is not None
            else snapshot_evidence_before_cleanup(task_ref, final_state)
        )
        if not snap.get("ok", True):
            raise RunweldError("report-prep-failed", str(snap.get("error") or "evidence snapshot failed"))

        candidates = list(snap.get("candidates") or [])
        recorded_facts = build_recorded_facts(task_ref, final_state, snapshot=snap)
        now = utc_now()

        if final_state.get("status") == "cancelled":
            narrative = build_deterministic_cancellation_narrative(recorded_facts, candidates)
            _doc, meta = publish_final_report_document(
                task_ref,
                status="ready",
                revision=1,
                recorded_facts=recorded_facts,
                candidates=candidates,
                narrative=narrative,
                mode="deterministic",
                generated_at=now,
                error=None,
                generation_id="",
                requested_at=None,
                attempt_id=None,
                forbidden_roots=forbidden_roots,
                save_candidates=True,
                db_file=db_file,
            )
        else:
            gen_id = uuid.uuid4().hex
            _doc, meta = publish_final_report_document(
                task_ref,
                status="pending",
                revision=1,
                recorded_facts=recorded_facts,
                candidates=candidates,
                narrative=None,
                mode=None,
                generated_at=None,
                error=None,
                generation_id=gen_id,
                requested_at=now,
                attempt_id=None,
                forbidden_roots=forbidden_roots,
                save_candidates=True,
                db_file=db_file,
            )
        final_report_status = meta["status"]
        final_report_revision = meta["revision"]
        final_report_generation_id = meta["generation_id"]
    except Exception as exc:  # noqa: BLE001 — preparation failure must never fail closure or pruning
        safe_err = sanitize_text(str(exc) or "final report preparation failed", forbidden_roots=forbidden_roots)
        final_report_status = "failed"
        final_report_revision = 1
        final_report_generation_id = ""
        final_report_error = safe_err
        try:
            fallback_facts = build_recorded_facts(
                task_ref,
                final_state,
                snapshot={
                    "ok": True,
                    "error": None,
                    "worktree_head": None,
                    "applicable_cycle_id": None,
                    "reviewed_head": None,
                    "commits": [],
                    "candidates": [],
                    "case_attachments": {},
                },
            )
            publish_final_report_document(
                task_ref,
                status="failed",
                revision=1,
                recorded_facts=fallback_facts,
                candidates=[],
                error=safe_err,
                generation_id="",
                requested_at=None,
                forbidden_roots=forbidden_roots,
                save_candidates=True,
                db_file=db_file,
            )
        except Exception:  # noqa: BLE001 — best-effort failure record
            try:
                db.upsert_final_report_record(
                    task_ref.pk,
                    status="failed",
                    revision=1,
                    error=safe_err,
                    generation_id="",
                    recorded_facts={},
                    db_file=db_file,
                )
            except Exception:  # noqa: BLE001
                pass

    # Write deterministic technical report.md synchronously (lists final-report.json in Durable Artifacts).
    report_path = write_task_report(task_ref, final_state)

    # Prune expired ephemeral files (briefs/, logs/) — both report.md and final-report.json survive.
    pruned = prune_expired_ephemeral_files(
        retention_days=factory_retention_days(task_ref.project.factory),
        db_file=db_file,
    )

    return {
        "report_path": report_path,
        "final_report_path": final_report_path,
        "final_report_status": final_report_status,
        "final_report_revision": final_report_revision,
        "final_report_generation_id": final_report_generation_id,
        "final_report_error": final_report_error,
        "pruned": pruned,
    }
