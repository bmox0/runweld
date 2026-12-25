"""Layer 0 task skill discovery, validation, resolution, and prompt formatting (pure stdlib)."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, cast

SKILL_SCOPES: tuple[str, ...] = ("project", "global")
PROJECT_SKILL_REL_DIRS: tuple[str, ...] = (".agents/skills", ".claude/skills", ".codex/skills")
EXCLUDED_SKILL_NAMES: frozenset[str] = frozenset({"runweld"})
MAX_SKILL_DESCRIPTION_CHARS: int = 200

_FM_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:(.*)$")
_BLOCK_SCALAR_RE = re.compile(r"^[>|](?:[+-][1-9]?|[1-9][+-]?)?$")
_DQ_ESCAPE_RE = re.compile(r'\\(["\\nrt])')
_DIVIDER_RE = re.compile(r"^[-*_]{3,}$")

_ROLE_TASK_SKILL_GUIDANCE: dict[str, str] = {
    "prototyper": (
        "Read the `SKILL.md` file(s) below that apply to this prototype before writing the artifact."
    ),
    "implementer": (
        "These skills were selected as helpful for this task. Use progressive disclosure: "
        "read the `SKILL.md` file(s) that apply to your current phase or fix before editing, "
        "and skip any that do not apply."
    ),
    "reviewer": (
        "These skills were selected as helpful for this task. Use progressive disclosure: "
        "read the `SKILL.md` file(s) relevant to the changed files/tests in your diff. "
        "When a listed skill clearly applies to the diff, its rules count as a producible written source."
    ),
    "verifier": (
        "These skills were selected as helpful for this task. "
        "Read any `SKILL.md` file below that helps verify the runtime or Done cases."
    ),
    "judge": (
        "These skills were selected as helpful for this task. "
        "Consult any relevant `SKILL.md` if needed when weighing findings, while keeping the standard verdict policy."
    ),
}


def _codex_root(home: Path, use_env: bool) -> Path:
    raw = os.environ.get("CODEX_HOME") if use_env else None
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return home / ".codex"


def _global_skill_roots(resolved_home: Path, *, use_env: bool) -> tuple[Path, ...]:
    return (
        resolved_home / ".agents" / "skills",
        _codex_root(resolved_home, use_env) / "skills",
        resolved_home / ".claude" / "skills",
        resolved_home / ".gemini" / "config" / "skills",
        resolved_home / ".config" / "opencode" / "skills",
    )


def _is_valid_single_line(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and "\n" not in value
        and "\r" not in value
        and "\0" not in value
    )


def _normalize_description(raw: str) -> str:
    collapsed = " ".join(raw.replace("\0", " ").split())
    if len(collapsed) <= MAX_SKILL_DESCRIPTION_CHARS:
        return collapsed
    return collapsed[: MAX_SKILL_DESCRIPTION_CHARS - 1].rstrip() + "…"


def _unquote_yaml_scalar(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        escapes = {'"': '"', "\\": "\\", "n": " ", "r": " ", "t": " "}
        return _DQ_ESCAPE_RE.sub(lambda m: escapes[m.group(1)], inner)
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text


def _parse_frontmatter_fields(fm_lines: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    idx = 0
    total = len(fm_lines)
    while idx < total:
        line = fm_lines[idx]
        if not line.strip() or line.lstrip().startswith("#"):
            idx += 1
            continue
        match = _FM_KEY_RE.match(line)
        if not match:
            idx += 1
            continue
        key = match.group(1).lower()
        rest = match.group(2).strip()
        if _BLOCK_SCALAR_RE.match(rest):
            collected: list[str] = []
            while idx + 1 < total:
                nxt = fm_lines[idx + 1]
                if nxt.strip() == "":
                    idx += 1
                    continue
                if nxt[0] in (" ", "\t"):
                    collected.append(nxt.strip())
                    idx += 1
                else:
                    break
            fields[key] = " ".join(collected)
        elif rest == "":
            collected_empty: list[str] = []
            while idx + 1 < total:
                nxt = fm_lines[idx + 1]
                if nxt.strip() == "":
                    idx += 1
                    continue
                if nxt[0] in (" ", "\t"):
                    collected_empty.append(nxt.strip())
                    idx += 1
                else:
                    break
            fields[key] = _unquote_yaml_scalar(" ".join(collected_empty))
        else:
            parts: list[str] = [rest]
            while idx + 1 < total:
                nxt = fm_lines[idx + 1]
                if nxt.strip() == "":
                    look = idx + 2
                    while look < total and fm_lines[look].strip() == "":
                        look += 1
                    if look < total and fm_lines[look][0] in (" ", "\t"):
                        idx += 1
                        continue
                    break
                if nxt[0] in (" ", "\t"):
                    parts.append(nxt.strip())
                    idx += 1
                else:
                    break
            fields[key] = _unquote_yaml_scalar(" ".join(parts))
        idx += 1
    return fields


def _first_prose_line(body_lines: list[str]) -> str:
    for raw_line in body_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if _DIVIDER_RE.match(stripped):
            continue
        return stripped
    return ""


def _parse_skill_markdown(text: str, *, fallback_name: str) -> tuple[str, str]:
    cleaned = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.split("\n")
    fm_lines: list[str] = []
    body_lines: list[str] = lines

    if lines and lines[0].strip() == "---":
        for end_idx in range(1, len(lines)):
            if lines[end_idx].strip() in ("---", "..."):
                fm_lines = lines[1:end_idx]
                body_lines = lines[end_idx + 1 :]
                break

    fields = _parse_frontmatter_fields(fm_lines) if fm_lines else {}
    raw_name = " ".join(fields.get("name", "").replace("\0", "").split())
    name = raw_name if raw_name else fallback_name.strip()

    raw_desc = fields.get("description", "").strip()
    if not raw_desc:
        raw_desc = _first_prose_line(body_lines)
    description = _normalize_description(raw_desc) if raw_desc else ""
    return name, description


def discover_skills(
    worktree: Path | None = None,
    *,
    home: Path | None = None,
    use_env: bool = True,
) -> list[dict[str, str]]:
    """Freshly discover project and global `SKILL.md` entries, deduplicated with project precedence."""
    scan_roots: list[tuple[str, Path]] = []
    if worktree is not None:
        wt_path = Path(worktree).expanduser()
        try:
            wt_is_dir = wt_path.is_dir()
        except OSError:
            wt_is_dir = False
        if wt_is_dir:
            for rel_dir in PROJECT_SKILL_REL_DIRS:
                scan_roots.append(("project", wt_path / rel_dir))

    resolved_home = Path.home() if home is None else Path(home).expanduser()
    for global_root in _global_skill_roots(resolved_home, use_env=use_env):
        scan_roots.append(("global", global_root))

    discovered: list[dict[str, str]] = []
    seen_names: set[str] = set()

    for scope, root in scan_roots:
        try:
            if not root.is_dir():
                continue
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue

        for entry in entries:
            skill_file = entry / "SKILL.md"
            try:
                if not skill_file.is_file():
                    continue
                resolved_file = skill_file.resolve()
                if not resolved_file.is_file():
                    continue
                text = resolved_file.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue

            name, description = _parse_skill_markdown(text, fallback_name=entry.name)
            name_key = name.lower()
            if not name_key or name_key in EXCLUDED_SKILL_NAMES or name_key in seen_names:
                continue
            seen_names.add(name_key)
            discovered.append(
                {
                    "name": name,
                    "scope": scope,
                    "path": str(resolved_file),
                    "description": description,
                }
            )

    discovered.sort(key=lambda item: (0 if item["scope"] == "project" else 1, item["name"].lower(), item["name"]))
    return discovered


def validate_run_skills(raw: Any) -> list[str]:
    """Validate raw `[[skills]]` entries from `run.toml` and return a list of problem messages."""
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list):
        return ["[[skills]] must be a list of skill tables"]

    entries = cast(list[Any], raw)
    problems: list[str] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            problems.append(f"skills[{idx}] must be a table")
            continue

        row = cast(dict[str, Any], item)
        name = row.get("name")
        if not _is_valid_single_line(name):
            problems.append(f"skills[{idx}].name must be a non-empty single-line string")
        else:
            assert isinstance(name, str)
            low = name.strip().lower()
            if low in seen_names:
                problems.append(f"duplicate skill name {name.strip()!r} in [[skills]]")
            seen_names.add(low)

        scope = row.get("scope")
        if not isinstance(scope, str) or scope.strip() not in SKILL_SCOPES:
            problems.append(
                f"skills[{idx}].scope must be one of {'|'.join(SKILL_SCOPES)} (got {scope!r})"
            )

        path = row.get("path")
        if not _is_valid_single_line(path):
            problems.append(f"skills[{idx}].path must be a non-empty single-line string")

        description = row.get("description")
        if description is not None and (not isinstance(description, str) or "\0" in description):
            problems.append(f"skills[{idx}].description must be a string")

    return problems


def normalize_run_skills(raw: Any) -> list[dict[str, str]]:
    """Normalize validated `[[skills]]` entries into clean `{name, scope, path, description}` dicts."""
    if not isinstance(raw, list):
        return []

    entries = cast(list[Any], raw)
    normalized: list[dict[str, str]] = []
    seen_names: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        row = cast(dict[str, Any], item)
        name = row.get("name")
        scope = row.get("scope")
        path = row.get("path")
        description = row.get("description")
        if not _is_valid_single_line(name) or not _is_valid_single_line(path):
            continue
        if not isinstance(scope, str) or scope.strip() not in SKILL_SCOPES:
            continue
        assert isinstance(name, str) and isinstance(path, str)
        clean_name = name.strip()
        low = clean_name.lower()
        if low in seen_names:
            continue
        seen_names.add(low)
        clean_desc = _normalize_description(description) if isinstance(description, str) else ""
        normalized.append(
            {
                "name": clean_name,
                "scope": scope.strip(),
                "path": path.strip(),
                "description": clean_desc,
            }
        )
    return normalized


def run_skill_contract_problems(skills: Any) -> list[str]:
    """Validate `[[skills]]` schema and verify every referenced `SKILL.md` path exists on disk."""
    problems = validate_run_skills(skills)
    if not isinstance(skills, list):
        return problems

    entries = cast(list[Any], skills)
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        row = cast(dict[str, Any], item)
        raw_path = row.get("path")
        if not _is_valid_single_line(raw_path):
            continue
        assert isinstance(raw_path, str)
        clean_path = raw_path.strip()
        raw_name = row.get("name")
        label = raw_name.strip() if _is_valid_single_line(raw_name) and isinstance(raw_name, str) else f"skills[{idx}]"
        try:
            exists = Path(clean_path).expanduser().is_file()
        except OSError:
            exists = False
        if not exists:
            problems.append(
                f"skill {label!r} references missing file {clean_path!r} — update or remove it from [[skills]] in run.toml"
            )
    return problems


def resolve_requested_skills(
    requested: list[str] | None,
    available: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Resolve requested skill names or paths against `available`, deduplicated in requested order."""
    if not requested or not available:
        return []

    by_name: dict[str, dict[str, str]] = {}
    by_path: dict[str, dict[str, str]] = {}
    for entry in available:
        name = entry.get("name")
        path = entry.get("path")
        if isinstance(name, str) and name.strip():
            by_name.setdefault(name.strip().lower(), entry)
        if isinstance(path, str) and path.strip():
            clean_path = path.strip()
            by_path.setdefault(clean_path, entry)
            try:
                resolved_path = str(Path(clean_path).expanduser().resolve())
                by_path.setdefault(resolved_path, entry)
            except OSError:
                pass

    resolved: list[dict[str, str]] = []
    seen_names: set[str] = set()
    for raw in requested:
        token = raw.strip()
        if not token:
            continue
        match = by_name.get(token.lower())
        if match is None:
            match = by_path.get(token)
        if match is None:
            try:
                match = by_path.get(str(Path(token).expanduser().resolve()))
            except OSError:
                match = None
        if match is None:
            continue
        key = match["name"].lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        resolved.append(match)
    return resolved


def _format_skill_bullet(skill: dict[str, str]) -> str:
    name = skill["name"]
    scope = skill["scope"]
    path = skill["path"]
    desc = skill.get("description", "").strip()
    if desc:
        return f"- `{name}` ({scope}) — {desc} (`{path}`)"
    return f"- `{name}` ({scope}) (`{path}`)"


def format_available_skills_block(skills: list[dict[str, str]], *, stage: str) -> str:
    """Format freshly discovered skills for Planner with stage-specific curation guidance."""
    clean = normalize_run_skills(skills)
    if not clean:
        return ""

    if stage == "plan":
        guidance = (
            "Review this fresh catalog with full knowledge of the plan and curate ONLY the skills helpful "
            "for Build and Review into `<task>/run.toml` as `[[skills]]` entries (`name`, `scope`, `path`, "
            "`description`). Do not carry discovery-only or already-completed prototype-only skills into "
            "`run.toml`. Leave `[[skills]]` omitted or empty if none apply."
        )
    elif stage in ("clarify", "clarify-bug", "prototype"):
        guidance = (
            "You may open any relevant `SKILL.md` on demand during discovery/research, and may pass "
            "prototype-only skill names in `prototyper.skills` when calling `spawn_prototyper` "
            "(without carrying discovery-only or prototype-only skills into `run.toml`)."
        )
    else:
        guidance = (
            "Read any relevant `SKILL.md` on demand when helpful for the current stage."
        )

    lines = [
        "## Available Skills (freshly discovered)",
        "",
        guidance,
        "",
        *(_format_skill_bullet(skill) for skill in clean),
    ]
    return "\n".join(lines)


def format_task_skills_block(skills: Any, *, role: str) -> str:
    """Format curated task skills for downstream roles with progressive-disclosure guidance."""
    clean = normalize_run_skills(skills)
    if not clean:
        return ""

    guidance = _ROLE_TASK_SKILL_GUIDANCE.get(
        role,
        "These skills were selected as helpful for this task. Read any `SKILL.md` file below that applies to your work.",
    )
    lines = [
        "## Task Skills",
        "",
        guidance,
        "",
        *(_format_skill_bullet(skill) for skill in clean),
    ]
    return "\n".join(lines)
