"""Deterministic repository inspection, env-file discovery, and AGENTS.md symlink helper."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
from typing import Any

from runweld.core.check_scope import CHECK_TOOLS, PACKAGE_MANAGERS, audit_command, package_metadata, package_scripts, read_repo_text
from runweld.core.models import ProjectRef
from runweld.git_ops.verify import git
from runweld.git_ops.worktree import _should_skip_dir, find_node_modules_dirs

_ENV_FILE_RE = re.compile(r"^\.env(\..+)?$")
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,63})\s*=")
_CHECK_NAME = re.compile(r"(?:^|[-_:])(?:check|lint|test|typecheck|eslint|circular|verify)(?:$|[-_:])")
_REQUIRED_LABEL = re.compile(r"^\W*(?:required(?:\s+(?:checks?|verification))|ci\s+checks?)\b", re.I)
_SENSITIVE_COMMAND = re.compile(r"(?:password|token|secret|api[_-]?key)\s*=|://[^\s/]+@", re.I)


def detect_default_branch(checkout: Path) -> str:
    proc = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=checkout, check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        raw = proc.stdout.strip()
        if "/" in raw:
            return raw.split("/", 1)[1].strip() or "main"
        return raw
    proc2 = git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout, check=False)
    if proc2.returncode == 0 and proc2.stdout.strip() and proc2.stdout.strip() != "HEAD":
        return proc2.stdout.strip()
    return "main"


def find_env_files(checkout: Path, *, max_depth: int = 4) -> list[str]:
    """Recursively find real local `.env*` files (never `.env.example`/`.sample`/`.template`/`.dist`)."""
    out: list[str] = []
    root = checkout.resolve()

    def _walk(cur: Path, depth: int) -> None:
        try:
            entries = list(cur.iterdir())
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if depth < max_depth and not _should_skip_dir(name):
                    _walk(entry, depth + 1)
            elif entry.is_file() and _ENV_FILE_RE.match(name):
                low = name.lower()
                if any(low.endswith(suf) for suf in _ENV_TEMPLATE_SUFFIXES):
                    continue
                rel = entry.relative_to(root).as_posix()
                out.append(rel)

    _walk(root, 0)
    return sorted(out)


def extract_env_var_names(checkout: Path, env_files: list[str] | None = None) -> list[str]:
    """Extract environment variable NAMES only (never secret values) from env templates & local env files."""
    candidates: list[Path] = []
    for tpl in (".env.example", ".env.sample", ".env.template", ".env.dist"):
        p = checkout / tpl
        if p.is_file() and not p.is_symlink():
            candidates.append(p)
    for rel in env_files or []:
        p = checkout / rel
        if p.is_file() and not p.is_symlink() and p not in candidates:
            candidates.append(p)

    names: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = _ENV_KEY_RE.match(line)
            if m:
                key = m.group(1)
                if key not in seen:
                    seen.add(key)
                    names.append(key)
    return names


def _detect_baseline_commands(checkout: Path) -> dict[str, Any]:
    checkout = checkout.resolve()
    phase: list[str] = []
    full: list[str] = []
    setup = ""
    dev = ""
    package_manager = ""
    scripts: dict[str, str] = {}

    if (checkout / "scripts" / "check").is_file():
        phase.append("scripts/check")
        full.append("scripts/check")
    if (checkout / "scripts" / "test").is_file():
        full.append("scripts/test")

    pkg_path = checkout / "package.json"
    if pkg_path.is_file():
        pkg = package_metadata(checkout, pkg_path)
        scripts = package_scripts(pkg)
        package_manager = _package_manager(checkout, checkout, pkg)

        def _run_script(name: str) -> str:
            if package_manager == "npm":
                return "npm test" if name == "test" else f"npm run {name}"
            return f"{package_manager} {name}"

        has_deps = bool(pkg.get("dependencies")) or bool(pkg.get("devDependencies"))
        if has_deps:
            setup = "npm ci" if (package_manager == "npm" and (checkout / "package-lock.json").is_file()) else f"{package_manager} install"
        if not phase:
            for cand in ("lint", "eslint", "check"):
                if cand in scripts:
                    phase.append(_run_script(cand))
                    break
            for cand in ("typecheck:all", "typecheck", "check-types"):
                if cand in scripts and _run_script(cand) not in phase:
                    phase.append(_run_script(cand))
                    break
        if not full:
            if "check:all" in scripts:
                full.append(_run_script("check:all"))
            else:
                for p in phase:
                    if p not in full:
                        full.append(p)
                if "test" in scripts and _run_script("test") not in full:
                    full.append(_run_script("test"))
        if "dev" in scripts:
            dev = _run_script("dev")
    elif (checkout / "pyproject.toml").is_file():
        try:
            text = (checkout / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        has_ruff = "[tool.ruff" in text
        if "[tool.poetry" in text:
            setup = "poetry install"
            if has_ruff and not phase:
                phase.append("poetry run ruff check .")
            if not full:
                full.extend([*phase, "poetry run pytest"])
        elif (checkout / "uv.lock").is_file():
            setup = "uv sync"
            if has_ruff and not phase:
                phase.append("uv run ruff check .")
            if not full:
                full.extend([*phase, "uv run pytest"])
        else:
            if has_ruff and not phase:
                phase.append("ruff check .")
            if not full:
                full.extend([*phase, "python3 -m pytest"])
    elif (checkout / "go.mod").is_file():
        if not phase:
            phase.append("go vet ./...")
        if not full:
            full.extend(["go vet ./...", "go test ./..."])
    elif (checkout / "Cargo.toml").is_file():
        if not phase:
            phase.append("cargo clippy -- -D warnings")
        if not full:
            full.extend(["cargo clippy -- -D warnings", "cargo test"])

    return {
        "phase": [command for command in phase if audit_command(checkout, command)["scope"] == "local"],
        "full": full,
        "required": [],
        "setup": setup,
        "dev": dev,
        "package_manager": package_manager,
        "scripts": scripts,
    }


def _package_manager(root: Path, cwd: Path, metadata: dict[str, Any]) -> str:
    name = str(metadata.get("packageManager") or "").partition("@")[0]
    if name in PACKAGE_MANAGERS:
        return name
    for path in (cwd, root):
        for manager, lockfile in (
            ("pnpm", "pnpm-lock.yaml"), ("yarn", "yarn.lock"), ("bun", "bun.lock"), ("bun", "bun.lockb"),
            ("npm", "package-lock.json"),
        ):
            if (path / lockfile).is_file():
                return manager
    return "npm"


def audit_project_checks(checkout: Path, checks: dict[str, Any], *, baseline: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return discovered and selected commands with their static scope and source files."""
    root = checkout.resolve()
    discovered: dict[str, list[str]] = {}
    declared_required: dict[str, list[str]] = {}
    selected: dict[str, list[str]] = {}
    baseline = baseline if baseline is not None else _detect_baseline_commands(root)
    for field in ("phase", "full", "required"):
        for command in baseline[field]:
            manifest = "scripts/" if command.startswith("scripts/") else ""
            if not manifest:
                manifest = next((name for name in ("package.json", "pyproject.toml", "go.mod", "Cargo.toml")
                                 if (root / name).is_file()), "")
            discovered.setdefault(command, []).append(command if manifest == "scripts/" else manifest or "repository")
        for command in checks.get(field, []):
            selected.setdefault(command, []).append(field)
    if checks.get("build"):
        selected.setdefault(checks["build"], []).append("build")
    for phase, commands in checks.get("phases", {}).items():
        for command in commands:
            selected.setdefault(command, []).append(f"phases.{phase}")

    def add(command: str, source: str, *, required: bool = False) -> None:
        sources = discovered.setdefault(command, [])
        if source not in sources:
            sources.append(source)
        if required:
            declared_required.setdefault(command, []).append(source)

    paths = git(
        "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
        ":(glob)**/AGENTS.md", ":(glob)**/package.json", ":(glob)**/scripts/*",
        ":(glob).github/workflows/*.yml", ":(glob).github/workflows/*.yaml",
        cwd=root, check=False,
    ).stdout.split("\0") if root.is_dir() else []
    for rel in sorted(set(paths) - {""}):
        path = root / rel
        if path.name == "package.json":
            metadata = package_metadata(root, path)
            pm = _package_manager(root, path.parent, metadata)
            prefix = _prefix(root, path.parent)
            for name in sorted(package_scripts(metadata)):
                if _CHECK_NAME.search(name) and re.fullmatch(r"[\w:.-]+", name):
                    command = "npm test" if pm == "npm" and name == "test" else f"{pm} run {name}"
                    add(prefix + command, rel)
        elif path.name == "AGENTS.md":
            prefix = _prefix(root, path.parent)
            required_section = False
            fenced = False
            for line in read_repo_text(root, path).splitlines():
                if line.lstrip().startswith("```"):
                    fenced = not fenced
                    continue
                required = bool(_REQUIRED_LABEL.match(line))
                if line.lstrip().startswith("#"):
                    required_section = required
                candidates = [line.strip()] if fenced else re.findall(r"`([^`]+)`", line)
                for command in candidates:
                    if _looks_like_check(command):
                        add(prefix + command.strip(), rel, required=required or required_section)
        elif path.parent == root / ".github/workflows":
            for command in re.findall(r"^\s*(?:-\s+)?run:\s+([^\n]+)", read_repo_text(root, path), re.M):
                command = command.strip().strip("'\"")
                if _looks_like_check(command):
                    add(command, rel)
        elif _CHECK_NAME.search(path.name):
            add(shlex.quote(rel), rel)

    return [
        {"command": command, "discovered": list(dict.fromkeys(discovered.get(command, []))),
         "declared_required": list(dict.fromkeys(declared_required.get(command, []))),
         "selected": selected.get(command, []), **audit_command(root, command)}
        for command in sorted(discovered.keys() | selected.keys())
    ]


def _prefix(root: Path, cwd: Path) -> str:
    return f"cd {shlex.quote(cwd.relative_to(root).as_posix())} && " if cwd != root else ""


def _looks_like_check(command: str) -> bool:
    words = command.split(maxsplit=1)
    if not words or _SENSITIVE_COMMAND.search(command):
        return False
    first = words[0]
    return (first in CHECK_TOOLS | PACKAGE_MANAGERS | {"cd", "npx", "bunx", "sh", "bash", "uv", "poetry",
                                                       "python", "python3", "test"} or first.startswith(("scripts/", "./")))


def check_audit_lines(audit: list[dict[str, Any]]) -> list[str]:
    lines = []
    for item in audit:
        selected = ", ".join(item["selected"]) or "unselected"
        discovered = ", ".join(item["discovered"])
        lines.append(f"  {item['command']} [{item['scope']}, {selected}]")
        lines.append(f"    {item['explanation']} ({item['source']})")
        if discovered:
            lines.append(f"    Discovered in {discovered}")
        if item["declared_required"]:
            lines.append(f"    Documented as required in {', '.join(item['declared_required'])}")
        if item["targets"]:
            lines.append(f"    Targets {', '.join(item['targets'])}")
    return lines


def detect_repo_facts(checkout: Path) -> dict[str, Any]:
    """Return deterministic, read-only facts about a repository for onboarding & Setup Assistant."""
    baseline = _detect_baseline_commands(checkout)
    env_files = find_env_files(checkout)
    env_var_names = extract_env_var_names(checkout, env_files)
    node_modules_dirs = find_node_modules_dirs(checkout)
    default_branch = detect_default_branch(checkout)

    try:
        top_entries = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in checkout.iterdir()
            if p.name != ".git"
        )[:80]
    except OSError:
        top_entries = []

    ignored_proc = git("status", "--ignored=matching", "--porcelain=v1", "-unormal", cwd=checkout, check=False)
    ignored_entries: list[str] = []
    if ignored_proc.returncode == 0:
        for line in ignored_proc.stdout.splitlines():
            if line.startswith("!! "):
                item = line[3:].strip().strip('"')
                if item and item != ".DS_Store":
                    ignored_entries.append(item)
        ignored_entries = ignored_entries[:40]

    return {
        "default_branch": default_branch,
        "has_agents_md": (checkout / "AGENTS.md").is_file(),
        "has_claude_md": (checkout / "CLAUDE.md").is_file(),
        "top_entries": top_entries,
        "ignored_entries": ignored_entries,
        "env_files": env_files,
        "env_var_names": env_var_names,
        "node_modules_dirs": node_modules_dirs,
        **baseline,
    }


def ensure_agents_symlink(project: ProjectRef, *, force: bool = False) -> bool:
    """Point `<factory>/projects/<slug>/AGENTS.md` as a symlink to `<checkout>/AGENTS.md` when repo has one."""
    repo_agents = (project.checkout / "AGENTS.md").resolve()
    if not repo_agents.is_file():
        return False
    dest = project.agents_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        try:
            if Path(os.readlink(dest)) == repo_agents:
                return True
        except OSError:
            pass
        dest.unlink()
        dest.symlink_to(repo_agents)
        return True
    if dest.exists():
        if not force:
            return False
        dest.unlink()
    dest.symlink_to(repo_agents)
    return True
