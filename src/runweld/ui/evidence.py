"""Stage evidence indexed from a task's records, never from requested paths."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from runweld.core.final_report import FINAL_REPORT_FILENAME
from runweld.errors import RunweldError
from runweld.factory.models import TaskRef
from runweld.state.schema import STAGES
from runweld.state.store import load_state, read_direct_bytes, task_worktree_path

DOCUMENTS = {
    "run.toml": "plan",
    "spec.md": "plan",
    "summary.md": "plan",
    "plan.md": "plan",
    "guide.md": "human-gate",
    "notes.md": "human-gate",
    "judge.md": "judge",
}
OPTIONAL_DOCUMENTS = {
    "handoff.md": "plan",
    "report.md": "finish",
}
IMPORTED_PLAN_DOCUMENTS = ("plan.md", "spec.md", "summary.md")
REVISION_SNAPSHOT_FILES = ("plan.md", "spec.md", "summary.md", "run.toml", "metadata.json")
IMAGE_TYPES = {
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
BRIEF_STAGES = {
    "scout": "plan",
    "brief": "plan",
    "prep": "plan",
    "prototyper": "prototype",
    "reviewer": "review",
    "verify": "review",
    "fix": "review",
    "judge": "judge",
    "land": "judge",
    "round": "rounds",
}
EVIDENCE_STAGES = (*STAGES, "rounds")
OBJECT_ID = re.compile(r"[0-9a-fA-F]{4,64}")
REVISION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
LANDED_COMMITS_LIMIT = 100
SCRATCH_DIRS = frozenset({
    ".cache", ".git", ".venv", "__pycache__", "node_modules", "scratch", "tmp",
    "browser-final", "browser-profile", ".browser-profile", "tab-browser-profile", "playwright-profile",
})


def _git_read(project: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "--no-pager", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
    )
    if proc.returncode:
        raise FileNotFoundError
    return proc.stdout


def _parse_commit_lines(raw: bytes) -> list[dict[str, str]]:
    commits: list[dict[str, str]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if "\x1f" not in line:
            continue
        sha, subject = line.split("\x1f", 1)
        sha = sha.strip()
        if not OBJECT_ID.fullmatch(sha):
            continue
        commits.append(
            {
                "sha": sha,
                "short_sha": sha[:12],
                "subject": subject.strip(),
            }
        )
    return commits


def list_landed_commits(
    repo_dir: Path,
    state: dict[str, Any],
    *,
    limit: int = LANDED_COMMITS_LIMIT,
) -> list[dict[str, str]]:
    """Return bounded chronological commits for a verified landed stack (`base..verified.head` / `merged_commit`)."""
    if not repo_dir.is_dir():
        return []
    raw_base = state.get("base")
    base = raw_base.strip() if isinstance(raw_base, str) and OBJECT_ID.fullmatch(raw_base.strip()) else None
    land_verified = ((state.get("judge") or {}).get("land") or {}).get("verified")
    raw_verified = land_verified.get("head") if isinstance(land_verified, dict) else None
    verified_head = (
        raw_verified.strip() if isinstance(raw_verified, str) and OBJECT_ID.fullmatch(raw_verified.strip()) else None
    )
    raw_merged = (state.get("finish") or {}).get("merged_commit")
    merged_commit = (
        raw_merged.strip() if isinstance(raw_merged, str) and OBJECT_ID.fullmatch(raw_merged.strip()) else None
    )
    if not verified_head and not merged_commit:
        return []

    max_count = max(1, int(limit))

    def _range_commits(start_sha: str, end_sha: str) -> list[dict[str, str]]:
        try:
            out = _git_read(
                repo_dir,
                "log",
                "--reverse",
                f"--max-count={max_count}",
                "--format=%H\x1f%s",
                f"{start_sha}..{end_sha}",
            )
        except (FileNotFoundError, OSError):
            return []
        return _parse_commit_lines(out)

    def _single_commit(tip_sha: str) -> list[dict[str, str]]:
        try:
            out = _git_read(repo_dir, "show", "-s", "--format=%H\x1f%s", tip_sha)
        except (FileNotFoundError, OSError):
            return []
        return _parse_commit_lines(out)[:1]

    for tip in (verified_head, merged_commit):
        if not tip:
            continue
        if base and base.lower() != tip.lower():
            commits = _range_commits(base, tip)
            if commits:
                return commits
        single = _single_commit(tip)
        if single:
            return single
    return []


def read_commit_patch(
    project: Path,
    state: dict[str, Any],
    sha: str,
    *,
    task_ref: TaskRef | None = None,
) -> bytes:
    if not OBJECT_ID.fullmatch(sha):
        raise FileNotFoundError
    records = [*((state.get("plan") or {}).get("phases") or []), *(state.get("rounds") or [])]
    for cycle in (state.get("review") or {}).get("cycles") or []:
        records.extend(cycle.get("fixes") or [])
    allowed: list[str] = [
        recorded
        for record in records
        for recorded in ((record.get("report") or {}).get("commits") or [])
        if isinstance(recorded, str)
    ]
    applied_commit = (state.get("spec") or {}).get("applied_commit")
    if isinstance(applied_commit, str):
        allowed.append(applied_commit)
    land = (state.get("judge") or {}).get("land") or {}
    verified_head = (land.get("verified") or {}).get("head")
    if isinstance(verified_head, str):
        allowed.append(verified_head)
    for backup in land.get("backups") or []:
        if isinstance(backup, dict):
            for key in ("head", "verdict_head"):
                val = backup.get(key)
                if isinstance(val, str):
                    allowed.append(val)
    finish_state = state.get("finish") or {}
    for key in ("merged_commit", "accepted_head"):
        val = finish_state.get(key)
        if isinstance(val, str):
            allowed.append(val)
    for landed_entry in list_landed_commits(project, state):
        allowed.append(landed_entry["sha"])
        allowed.append(landed_entry["short_sha"])
    if task_ref is not None:
        try:
            report_doc = read_task_final_report(task_ref)
        except (FileNotFoundError, OSError):
            report_doc = None
        if isinstance(report_doc, dict):
            for sec in report_doc.get("sections") or []:
                if isinstance(sec, dict) and sec.get("id") == "changes":
                    for entry in sec.get("commits") or []:
                        if isinstance(entry, dict) and isinstance(entry.get("sha"), str):
                            allowed.append(entry["sha"])
                elif isinstance(sec, dict) and sec.get("id") == "integration":
                    for key in ("merge_sha", "accepted_head"):
                        val = sec.get(key)
                        if isinstance(val, str):
                            allowed.append(val)
            rec_facts = report_doc.get("recorded_facts")
            if isinstance(rec_facts, dict):
                for entry in rec_facts.get("commits") or []:
                    if isinstance(entry, dict) and isinstance(entry.get("sha"), str):
                        allowed.append(entry["sha"])
                integ = rec_facts.get("integration")
                if isinstance(integ, dict):
                    for key in ("merge_sha", "accepted_head"):
                        val = integ.get(key)
                        if isinstance(val, str):
                            allowed.append(val)
    if not any(sha.lower() == recorded.lower() for recorded in allowed):
        raise FileNotFoundError

    # A recorded abbreviation identifies a Git object, never a ref with the same name.
    object_ids = _git_read(project, "rev-parse", "--disambiguate=" + sha.lower()).splitlines()
    if len(object_ids) != 1:
        raise FileNotFoundError
    commit = object_ids[0].decode("ascii")
    if _git_read(project, "cat-file", "-t", commit).strip() != b"commit":
        raise FileNotFoundError
    return _git_read(
        project,
        "show",
        "--format=medium",
        "--encoding=UTF-8",
        "--patch",
        "--binary",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-show-signature",
        "--submodule=short",
        "--diff-merges=first-parent",
        commit,
        "--",
    )


def is_direct_path(path: Path) -> bool:
    """Reject symlinks, including ancestors, so a record cannot alias another file."""
    try:
        return path.resolve() == path
    except (OSError, ValueError, RuntimeError):
        return False


def load_ui_task(task_ref: TaskRef) -> dict[str, Any]:
    if not is_direct_path(task_ref.task_dir):
        raise RunweldError("unavailable-task", "The task directory is unavailable.")
    return load_state(task_ref)


def read_task_final_report(task_ref: TaskRef) -> dict[str, Any]:
    """Read `<task>/final-report.json` via direct symlink-safe open and verify task scoping."""
    if not is_direct_path(task_ref.task_dir):
        raise FileNotFoundError
    report_path = task_ref.task_dir / FINAL_REPORT_FILENAME
    if not is_direct_path(report_path):
        raise FileNotFoundError
    raw = read_direct_bytes(report_path)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FileNotFoundError from exc
    if not isinstance(doc, dict):
        raise FileNotFoundError
    if doc.get("task_id") != task_ref.task_id or doc.get("project") != task_ref.project.key:
        raise FileNotFoundError
    return doc


def _available(path: Path) -> bool:
    try:
        return is_direct_path(path) and path.is_file()
    except OSError:
        return False


def _available_dir(path: Path) -> bool:
    try:
        return is_direct_path(path) and path.is_dir()
    except OSError:
        return False


def _is_safe_revision_name(raw: Any) -> bool:
    return isinstance(raw, str) and raw not in (".", "..") and bool(REVISION_NAME_RE.fullmatch(raw))


def _recorded_file(
    task_dir: Path,
    raw: Any,
    *,
    external: bool = False,
    task_root_fallback: bool = True,
    watch: Callable[[Path], None] | None = None,
) -> Path | None:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        return None
    path = Path(raw)
    if not path.name or ".." in path.parts:
        return None
    if path.is_absolute():
        if not external and not path.is_relative_to(task_dir):
            return None
        if watch:
            watch(path)
        return path if is_direct_path(path) else None
    base = task_dir if path.parts[:1] in (("artifacts",), ("briefs",)) else task_dir / "artifacts"
    candidate = base / path
    if watch:
        watch(candidate)
        if task_root_fallback:
            watch(task_dir / path)
    if task_root_fallback and not _available(candidate) and _available(task_dir / path):
        candidate = task_dir / path
    return candidate if is_direct_path(candidate) else None


@dataclass(frozen=True)
class Evidence:
    descriptor: dict[str, Any]
    path: Path | None = None

    def read(self, project: Path) -> bytes:
        if self.path is not None:
            return read_direct_bytes(self.path)
        revision = self.descriptor["revision"]
        name = self.descriptor["name"]
        if not revision:
            raise FileNotFoundError
        return _git_read(project, "cat-file", "blob", f"{revision}:{name}")


def _finding_source(task_ref: TaskRef, state: dict[str, Any], cycle: dict[str, Any], finding: dict[str, Any]) -> Evidence | None:
    raw = finding.get("where")
    if not isinstance(raw, str):
        return None
    name, _, line = raw.rpartition(":")
    if not name or "\0" in name or not re.fullmatch(r"[0-9]{1,9}", line) or int(line) == 0:
        return None
    path = Path(name)
    if ".." in path.parts:
        return None
    if path.is_absolute():
        tree = task_worktree_path(task_ref, state)
        checkout = task_ref.project.checkout
        if path.is_relative_to(tree):
            path = path.relative_to(tree)
        elif path.is_relative_to(checkout):
            path = path.relative_to(checkout)
        else:
            return None
    if not path.parts:
        return None
    span = finding.get("range")
    revision = span.rsplit("..", 1)[-1] if isinstance(span, str) and span else finding.get("head") or cycle.get("head")
    if not isinstance(revision, str) or not OBJECT_ID.fullmatch(revision):
        revision = None
    return Evidence(
        {
            "id": f"review:finding:{cycle.get('id')}:{finding.get('id')}",
            "stage": "review",
            "name": path.as_posix(),
            "type": "source",
            "available": None if revision else False,
            "cycle": cycle.get("id"),
            "finding": finding.get("id"),
            "line": int(line),
            "revision": revision,
        }
    )


def recorded_capture_paths(
    task_dir: Path, cycles: list[dict[str, Any]], *, watch: Callable[[Path], None] | None = None,
) -> dict[str, Path]:
    artifacts = task_dir / "artifacts"
    return {
        raw: path
        for cycle in cycles
        for result in (cycle.get("results") or [])
        for record in (result, *(result.get("steps") or []))
        if (path := _recorded_file(task_dir, raw := record.get("capture"), task_root_fallback=False, watch=watch)) is not None
        and path.is_relative_to(artifacts)
    }


def capture_id(task_dir: Path, path: Path) -> str:
    return f"review:{path.relative_to(task_dir).as_posix()}"


def baseline_log_evidence_id(task_dir: Path, raw_log_path: Any) -> str | None:
    """Return the symlink-safe `plan:logs/baseline-*.log` evidence ID if available, else None."""
    if not isinstance(raw_log_path, str) or not raw_log_path or "\0" in raw_log_path:
        return None
    logs_dir = task_dir / "logs"
    if not _available_dir(logs_dir):
        return None
    candidate = Path(raw_log_path)
    if ".." in candidate.parts:
        return None
    if not candidate.is_absolute():
        candidate = task_dir / candidate
    if candidate.parent != logs_dir:
        return None
    if not (candidate.name.startswith("baseline-") and candidate.name.endswith(".log")):
        return None
    if not _available(candidate):
        return None
    return f"plan:{candidate.relative_to(task_dir).as_posix()}"


def _file_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def _scratch_dir(path: Path) -> bool:
    name = path.name.lower()
    try:
        return (
            name in SCRATCH_DIRS
            or (path.parent.name.startswith("review") and name.startswith("profile"))
            or (path / "Local State").is_file()
            or (path / ".git").exists()
            or ((path / "node_modules").is_dir() and (path / "package.json").is_file())
        )
    except OSError:
        return True


@dataclass(frozen=True)
class EvidenceIndex:
    entries: dict[str, Evidence]
    capture_ids: dict[str, str]
    watched: dict[Path, tuple[int, int, int, int, int] | None]

    def unchanged(self) -> bool:
        return all(_file_stamp(path) == stamp for path, stamp in self.watched.items())

    def catalog(self) -> dict[str, Any]:
        evidence: dict[str, list[dict[str, Any]]] = {stage: [] for stage in EVIDENCE_STAGES}
        for item in self.entries.values():
            evidence[item.descriptor["stage"]].append(item.descriptor)
        return {"evidence": evidence, "capture_ids": self.capture_ids}


def index_evidence(task_ref: TaskRef, state: dict[str, Any]) -> EvidenceIndex:
    task_dir = task_ref.task_dir
    entries: dict[str, Evidence] = {}
    watched: dict[Path, tuple[int, int, int, int, int] | None] = {}

    def watch(path: Path) -> tuple[int, int, int, int, int] | None:
        if path not in watched:
            watched[path] = _file_stamp(path)
        return watched[path]

    def watch_record(path: Path) -> None:
        watch(path)
        for parent in path.parents:
            watch(parent)
            if parent == task_dir:
                break

    def add(stage: str, path: Path, *, primary: bool = False) -> str:
        stamp = watch(path)
        relative = path.relative_to(task_dir).as_posix() if path.is_relative_to(task_dir) else None
        key = relative or "external-" + sha256(str(path).encode()).hexdigest()
        item_id = f"{stage}:{key}"
        suffix = path.suffix.lower()
        kind = (
            "image"
            if suffix in IMAGE_TYPES
            else "html"
            if suffix in (".html", ".htm")
            else "markdown"
            if suffix in (".md", ".markdown")
            else "text"
        )
        descriptor = {
            "id": item_id,
            "stage": stage,
            "name": path.name,
            "path": relative,
            "type": kind,
            "available": _available(path),
        }
        if primary:
            descriptor["primary"] = True
        if descriptor["available"] and stamp is not None:
            descriptor["version"] = sha256(repr(stamp).encode()).hexdigest()[:16]
        entries[item_id] = Evidence(descriptor, path)
        return item_id

    for filename, stage in DOCUMENTS.items():
        add(stage, task_dir / filename)
    for filename, stage in OPTIONAL_DOCUMENTS.items():
        opt_path = task_dir / filename
        watch(opt_path)
        if _available(opt_path):
            add(stage, opt_path)

    imported_dir = task_dir / "imported"
    watch(imported_dir)
    if _available_dir(imported_dir):
        for filename in IMPORTED_PLAN_DOCUMENTS:
            imp_path = imported_dir / filename
            watch(imp_path)
            if _available(imp_path):
                add("plan", imp_path)

    revisions_dir = task_dir / "revisions"
    watch(revisions_dir)
    if _available_dir(revisions_dir):
        revision_names: list[str] = []
        seen_revs: set[str] = set()
        plan_state = state.get("plan")
        raw_revisions = plan_state.get("revisions") if isinstance(plan_state, dict) else None
        if isinstance(raw_revisions, list):
            for rec in raw_revisions:
                if not isinstance(rec, dict):
                    continue
                rev = rec.get("revision")
                if _is_safe_revision_name(rev) and rev not in seen_revs:
                    seen_revs.add(rev)
                    revision_names.append(rev)
        try:
            disk_entries = sorted(revisions_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            disk_entries = []
        for entry in disk_entries:
            rev = entry.name
            if _is_safe_revision_name(rev) and rev not in seen_revs and _available_dir(entry):
                seen_revs.add(rev)
                revision_names.append(rev)
        for rev in revision_names:
            rev_dir = revisions_dir / rev
            watch(rev_dir)
            if rev_dir.parent != revisions_dir or not _available_dir(rev_dir):
                continue
            for filename in REVISION_SNAPSHOT_FILES:
                snap_path = rev_dir / filename
                watch(snap_path)
                if _available(snap_path):
                    add("plan", snap_path)

    logs_dir = task_dir / "logs"
    watch(logs_dir)
    if _available_dir(logs_dir):
        try:
            log_entries = sorted(logs_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            log_entries = []
        for entry in log_entries:
            if not (entry.name.startswith("baseline-") and entry.name.endswith(".log")):
                continue
            watch(entry)
            if _available(entry):
                add("plan", entry)

    discovery = state.get("discovery") or {}
    prototype = _recorded_file(task_dir, (discovery.get("prototype") or {}).get("artifact"), external=True, watch=watch_record)
    bug = _recorded_file(task_dir, (discovery.get("bug") or {}).get("artifact"), watch=watch_record)
    cycles = (state.get("review") or {}).get("cycles") or []
    artifacts = task_dir / "artifacts"
    captures = recorded_capture_paths(task_dir, cycles, watch=watch_record)
    capture_paths = set(captures.values())
    briefs = task_dir / "briefs"
    for directory in (artifacts, briefs):
        watch(directory)
        if not is_direct_path(directory):
            continue
        paths = []
        for root, folders, files in os.walk(directory):
            parent = Path(root)
            for name in folders:
                watch(parent / name)
            folders[:] = [
                name for name in folders
                if not (parent / name).is_symlink() and not _scratch_dir(parent / name)
            ]
            paths.extend(parent / name for name in files if name != FINAL_REPORT_FILENAME)
        for path in sorted(paths):
            if path in capture_paths or path in (prototype, bug) or not _available(path):
                continue
            if directory == briefs:
                stage = BRIEF_STAGES.get(path.name.split("-", 1)[0], "build")
            else:
                parts = path.relative_to(artifacts).parts[:-1]
                stage = parts[0] if parts and parts[0] in EVIDENCE_STAGES else "prototype"
            add(stage, path)

    for stage, path in (("prototype", prototype), ("clarify", bug)):
        if path is not None:
            add(stage, path, primary=True)
    capture_ids = {path: add("review", path) for path in sorted(capture_paths)}

    for phase in (state.get("plan") or {}).get("phases") or []:
        if isinstance(phase.get("n"), int):
            add("build", briefs / f"phase-{phase['n']}.md")
    for rnd in state.get("rounds") or []:
        if isinstance(rnd.get("n"), int):
            add("rounds", briefs / f"round-{rnd['n']}.md")

    for cycle in cycles:
        cycle_id = cycle.get("id")
        if isinstance(cycle_id, int):
            add("review", briefs / f"verify-cycle-{cycle_id}.md")
            add("judge", briefs / f"judge-cycle-{cycle_id}.md")
            for fix in cycle.get("fixes") or []:
                if isinstance(fix.get("n"), int):
                    add("review", briefs / f"fix-c{cycle_id}-{fix['n']}.md")
        for record in (cycle.get("reviews") or []) + (cycle.get("findings") or []):
            assignment = record.get("assignment")
            if isinstance(assignment, str) and re.fullmatch(r"[a-zA-Z0-9-]+", assignment):
                add("review", briefs / f"reviewer-{assignment}.md")
        for finding in cycle.get("findings") or []:
            source = _finding_source(task_ref, state, cycle, finding)
            if source is not None:
                entries[source.descriptor["id"]] = source

    return EvidenceIndex(entries, {raw: capture_ids[path] for raw, path in captures.items()}, watched)
