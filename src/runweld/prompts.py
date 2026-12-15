"""Declarative Markdown prompt templates with `{{variable}}` interpolation."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from runweld.errors import RunweldError
from runweld.guides.loader import resources_root

_VAR_RE = re.compile(r"\{\{(\w+)\}\}")


def prompts_dir() -> Path:
    return resources_root() / "prompts"


def read_prompt_template(name: str) -> str:
    """Read a raw prompt template from `<package>/resources/prompts/<name>`."""
    rel = name if name.endswith(".md") else f"{name}.md"
    base = prompts_dir().resolve()
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise RunweldError("bad-prompt", f"prompt path escapes prompts/: {name!r}") from None
    if not target.is_file():
        raise RunweldError(
            "missing-prompt",
            f"prompt template {rel!r} not found under {base}",
            "reinstall Runweld or restore the resources/prompts/ directory",
        )
    return target.read_text(encoding="utf-8")


def render_prompt(name: str, values: dict[str, Any] | None = None, **kwargs: Any) -> str:
    """Render `prompts/<name>` replacing `{{var}}` placeholders with supplied values."""
    merged: dict[str, Any] = {}
    if values:
        merged.update(values)
    merged.update(kwargs)
    raw = read_prompt_template(name)

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        val = merged.get(key)
        return "" if val is None else str(val)

    rendered = _VAR_RE.sub(_replace, raw)
    # Collapse runs of 3+ blank lines produced by optional empty blocks while keeping trailing newline.
    rendered = re.sub(r"\n{3,}", "\n\n", rendered).strip() + "\n"
    return rendered


def list_prompt_templates() -> list[str]:
    base = prompts_dir()
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.glob("*.md") if p.is_file())
