"""Deterministic repository inspection, env-file discovery, and AGENTS.md symlink helper."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

from runweld.factory.models import ProjectRef
from runweld.git_ops.verify import git

_SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        ".next",
        "dist",
        "dist-server",
        "dist-demo",
        "build",
        "out",
        "out-demo",
        "coverage",
        ".turbo",
        "vendor",
        "target",
        ".venv",
        "venv",
        ".pnpm-store",
        "openspec",
    }
)
_ENV_FILE_RE = re.compile(r"^\.env(\..+)?$")
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,63})\s*=")


def _should_skip_dir(name: str) -> bool:
    return name in _SKIP_DIRS or name.startswith(".") or name.startswith(("dist-", "out-"))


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


def find_node_modules_dirs(checkout: Path, *, max_depth: int = 3) -> list[str]:
    """Locate `node_modules` directories inside `checkout` (root + monorepo packages up to `max_depth`)."""
    found: list[str] = []
    root = checkout.resolve()

    def _walk(cur: Path, depth: int) -> None:
        try:
            entries = list(cur.iterdir())
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if entry.is_symlink() or not entry.is_dir():
                continue
            if name == "node_modules":
                found.append(entry.relative_to(root).as_posix())
                continue
            if depth < max_depth and not _should_skip_dir(name):
                _walk(entry, depth + 1)

    _walk(root, 0)
    return sorted(found)


def _detect_baseline_commands(checkout: Path) -> dict[str, Any]:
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
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pkg = {}
        raw_scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        scripts = {str(k): str(v) for k, v in raw_scripts.items() if isinstance(k, str) and isinstance(v, str)}
        pm_field = str(pkg.get("packageManager") or "")
        if (checkout / "pnpm-lock.yaml").is_file() or pm_field.startswith("pnpm"):
            package_manager = "pnpm"
        elif (checkout / "yarn.lock").is_file() or pm_field.startswith("yarn"):
            package_manager = "yarn"
        elif (checkout / "bun.lock").is_file() or (checkout / "bun.lockb").is_file() or pm_field.startswith("bun"):
            package_manager = "bun"
        else:
            package_manager = "npm"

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
        "phase": phase,
        "full": full,
        "required": list(full),
        "setup": setup,
        "dev": dev,
        "package_manager": package_manager,
        "scripts": scripts,
    }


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
