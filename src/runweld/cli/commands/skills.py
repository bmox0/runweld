"""Global `/runweld` agent skill installer (`runweld skills {install|status|uninstall}`)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable

from runweld import __version__
from runweld.engine.herdr import hc_status
from runweld.errors import RunweldError
from runweld.guides.loader import resources_root

SKILL_NAME = "runweld"
MARKER_FILENAME = ".runweld-skill.json"

TargetResolver = Callable[[Path, bool], Path]


def _codex_root(home: Path, use_env: bool) -> Path:
    raw = os.environ.get("CODEX_HOME") if use_env else None
    return Path(raw).expanduser() if raw else (home / ".codex")


SKILL_TARGETS: dict[str, TargetResolver] = {
    "agents": lambda home, _use_env: home / ".agents" / "skills" / SKILL_NAME,
    "codex": lambda home, use_env: _codex_root(home, use_env) / "skills" / SKILL_NAME,
    "claude": lambda home, _use_env: home / ".claude" / "skills" / SKILL_NAME,
    "agy": lambda home, _use_env: home / ".gemini" / "config" / "skills" / SKILL_NAME,
    "opencode": lambda home, _use_env: home / ".config" / "opencode" / "skills" / SKILL_NAME,
}

_CLIENT_BINARIES: dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "agy": "agy",
    "opencode": "opencode",
}


def _client_config_root(target: str, home: Path, use_env: bool) -> Path | None:
    if target == "codex":
        return _codex_root(home, use_env)
    if target == "claude":
        return home / ".claude"
    if target == "agy":
        return home / ".gemini"
    if target == "opencode":
        return home / ".config" / "opencode"
    return None


def skill_source_dir() -> Path:
    return (resources_root() / "skills" / SKILL_NAME).resolve()


def _resolve_home(args: Any) -> tuple[Path, bool]:
    raw_home = getattr(args, "home", None)
    if raw_home:
        return Path(raw_home).expanduser().resolve(), False
    return Path.home().resolve(), True


def resolve_target_path(target: str, *, home: Path, use_env: bool) -> Path:
    resolver = SKILL_TARGETS.get(target)
    if resolver is None:
        raise RunweldError(
            "unknown-skill-target",
            f"unknown skill target {target!r}",
            f"available targets: {', '.join(SKILL_TARGETS)}",
        )
    return resolver(home, use_env).resolve()


def is_target_detected(target: str, *, home: Path, use_env: bool) -> bool:
    if target == "agents":
        return True
    root = _client_config_root(target, home, use_env)
    if root is not None and root.is_dir():
        return True
    if not use_env:
        return False
    binary = _CLIENT_BINARIES.get(target)
    return bool(binary and shutil.which(binary))


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_marker(dst_dir: Path) -> dict[str, Any] | None:
    marker_path = dst_dir / MARKER_FILENAME
    if not marker_path.is_file():
        return None
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def list_installed_managed_targets(*, home: Path | None = None) -> list[str]:
    """Return target names that currently have a Runweld-managed `/runweld` skill installed."""
    use_env = home is None
    resolved_home = Path.home().resolve() if home is None else home.expanduser().resolve()
    managed: list[str] = []
    for name in SKILL_TARGETS:
        dst = resolve_target_path(name, home=resolved_home, use_env=use_env)
        if not (dst / "SKILL.md").is_file():
            continue
        marker = _read_marker(dst)
        if isinstance(marker, dict) and marker.get("skill") == SKILL_NAME:
            managed.append(name)
    return managed


def _atomic_install_skill_dir(src_dir: Path, dst_dir: Path, marker: dict[str, Any]) -> None:
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=f".{SKILL_NAME}.stage.", dir=str(dst_dir.parent)))
    stage = stage_parent / SKILL_NAME
    backup: Path | None = None
    try:
        shutil.copytree(
            src_dir,
            stage,
            symlinks=False,
            ignore=shutil.ignore_patterns("__pycache__", ".DS_Store", "*.pyc"),
        )
        marker_text = json.dumps(marker, indent=2, sort_keys=True) + "\n"
        (stage / MARKER_FILENAME).write_text(marker_text, encoding="utf-8")

        if dst_dir.exists() or dst_dir.is_symlink():
            backup = Path(tempfile.mkdtemp(prefix=f".{SKILL_NAME}.backup.", dir=str(dst_dir.parent))) / SKILL_NAME
            os.replace(dst_dir, backup)
        try:
            os.replace(stage, dst_dir)
        except BaseException:
            if backup is not None and (backup.exists() or backup.is_symlink()) and not dst_dir.exists():
                with contextlib.suppress(OSError):
                    os.replace(backup, dst_dir)
            raise
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(stage_parent, ignore_errors=True)
        if backup is not None:
            with contextlib.suppress(OSError):
                shutil.rmtree(backup.parent, ignore_errors=True)


def _expand_targets(raw_targets: list[str] | None, *, default: list[str], home: Path, use_env: bool) -> list[str]:
    chosen = list(raw_targets or default)
    selected: list[str] = []
    for item in chosen:
        if item == "all":
            for name in SKILL_TARGETS:
                if name not in selected:
                    selected.append(name)
        elif item == "auto":
            for name in SKILL_TARGETS:
                if is_target_detected(name, home=home, use_env=use_env) and name not in selected:
                    selected.append(name)
        elif item in SKILL_TARGETS:
            if item not in selected:
                selected.append(item)
        else:
            raise RunweldError(
                "unknown-skill-target",
                f"unknown skill target {item!r}",
                f"choose from: auto, all, {', '.join(SKILL_TARGETS)}",
            )
    return selected


def _emit(payload: dict[str, Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def cmd_skills_install(args: Any) -> int:
    src_dir = skill_source_dir()
    skill_md = src_dir / "SKILL.md"
    if not skill_md.is_file():
        raise RunweldError(
            "missing-skill-source",
            f"bundled skill `{SKILL_NAME}` not found at {skill_md}",
            "reinstall Runweld or restore `resources/skills/runweld/SKILL.md`",
        )
    digest = _sha256_file(skill_md)
    home, use_env = _resolve_home(args)
    targets = _expand_targets(getattr(args, "target", None), default=["auto"], home=home, use_env=use_env)

    marker = {
        "skill": SKILL_NAME,
        "version": __version__,
        "sha256": digest,
    }
    installed: list[dict[str, Any]] = []
    for name in targets:
        dst = resolve_target_path(name, home=home, use_env=use_env)
        _atomic_install_skill_dir(src_dir, dst, marker)
        installed.append({"name": name, "path": str(dst)})

    herdr = hc_status()
    if herdr["available"] and herdr["server_running"]:
        h_ver = f" ({herdr['version']})" if herdr.get("version") else ""
        hc_line = f"herdr-core (hc): OK — {herdr['path']}{h_ver} (running)"
    elif herdr["available"]:
        hc_line = (
            f"herdr-core (hc): STOPPED — {herdr['path']} "
            "(auto-started on clean autonomous runs, or run `hc server start`)"
        )
    else:
        hc_line = (
            "herdr-core (hc): MISSING — required for autonomous runs. "
            "Install from https://herdr.dev/core/ (see `runweld help guide install`)."
        )

    payload = {
        "ok": True,
        "skill": SKILL_NAME,
        "version": __version__,
        "source": str(src_dir),
        "sha256": digest,
        "installed": installed,
        "herdr": herdr,
    }
    lines = [
        f"Installed global `/{SKILL_NAME}` skill (v{__version__}, sha256={digest[:12]}) to {len(installed)} target(s):",
        *[f"  {item['name']:<10} {item['path']}" for item in installed],
        hc_line,
    ]
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_skills_status(args: Any) -> int:
    src_dir = skill_source_dir()
    skill_md = src_dir / "SKILL.md"
    src_sha = _sha256_file(skill_md) if skill_md.is_file() else ""
    home, use_env = _resolve_home(args)

    rows: list[dict[str, Any]] = []
    for name in SKILL_TARGETS:
        dst = resolve_target_path(name, home=home, use_env=use_env)
        detected = is_target_detected(name, home=home, use_env=use_env)
        dst_md = dst / "SKILL.md"
        installed = dst_md.is_file()
        marker = _read_marker(dst) if installed else None
        installed_version = marker.get("version") if isinstance(marker, dict) else None
        up_to_date = False
        if installed and src_sha:
            try:
                up_to_date = _sha256_file(dst_md) == src_sha and (installed_version in (None, __version__))
            except OSError:
                up_to_date = False
        rows.append(
            {
                "name": name,
                "path": str(dst),
                "detected": detected,
                "installed": installed,
                "up_to_date": up_to_date,
                "installed_version": installed_version,
            }
        )

    payload = {
        "skill": SKILL_NAME,
        "version": __version__,
        "source": str(src_dir),
        "sha256": src_sha,
        "targets": rows,
    }
    lines = [
        f"Skill `/{SKILL_NAME}` (source: {src_dir}, v{__version__}, sha256={src_sha[:12] or 'missing'}):",
    ]
    for r in rows:
        if r["installed"]:
            st_lbl = "UP-TO-DATE" if r["up_to_date"] else "OUTDATED"
        else:
            st_lbl = "MISSING" if r["detected"] else "NOT INSTALLED"
        ver = f" v{r['installed_version']}" if r["installed_version"] else ""
        det = " (detected)" if r["detected"] else ""
        lines.append(f"  {r['name']:<10} [{st_lbl:<13}]{ver} {r['path']}{det}")
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_skills_uninstall(args: Any) -> int:
    home, use_env = _resolve_home(args)
    targets = _expand_targets(getattr(args, "target", None), default=["all"], home=home, use_env=use_env)

    results: list[dict[str, Any]] = []
    for name in targets:
        dst = resolve_target_path(name, home=home, use_env=use_env)
        removed = False
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
            removed = True
        elif dst.is_dir():
            shutil.rmtree(dst)
            removed = True
        results.append({"name": name, "path": str(dst), "removed": removed})

    removed_rows = [r for r in results if r["removed"]]
    payload = {
        "ok": True,
        "skill": SKILL_NAME,
        "removed": removed_rows,
        "targets": results,
    }
    if removed_rows:
        lines = [
            f"Removed global `/{SKILL_NAME}` skill from {len(removed_rows)} target(s):",
            *[f"  {r['name']:<10} {r['path']}" for r in removed_rows],
        ]
    else:
        lines = [f"No installed `/{SKILL_NAME}` skill found in selected target(s)."]
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)
