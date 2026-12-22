"""Pluggable CLI agent runners (built-in: agy, claude, codex, opencode; extensible registry)."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from runweld.runners.agy import AgyRunner
from runweld.runners.base import (
    AgentRunner,
    BaseRunner,
    EventCallback,
    RunEvent,
    RunRequest,
    RunResult,
    RunUsage,
    RunnerCapabilities,
    RunnerRegistry,
    ToolProbe,
)
from runweld.runners.claude import ClaudeRunner
from runweld.runners.codex import CodexRunner
from runweld.runners.opencode import OpencodeRunner


def build_default_registry() -> RunnerRegistry:
    reg = RunnerRegistry()
    reg.register(AgyRunner(), aliases=("antigravity",))
    reg.register(ClaudeRunner(), aliases=("claude-code",))
    reg.register(CodexRunner(), aliases=("openai",))
    reg.register(OpencodeRunner())
    return reg


DEFAULT_REGISTRY = build_default_registry()


async def test_runner_connection(
    provider: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    cwd: Path | None = None,
    binary_override: str | None = None,
    registry: RunnerRegistry | None = None,
) -> dict[str, Any]:
    reg = registry or DEFAULT_REGISTRY
    runner = reg.get(provider)
    if runner is None:
        return {
            "provider": provider,
            "ok": False,
            "error": f"unknown runner {provider!r} (available: {', '.join(reg.list_names())})",
        }
    started = time.monotonic()
    req = RunRequest(
        prompt="Reply with the single word OK.",
        cwd=(cwd or Path.cwd()).resolve(),
        model=model,
        effort=effort,
        read_only=True,
        timeout_seconds=60.0,
        binary_override=binary_override,
    )
    res = await runner.run(req)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "provider": runner.name,
        "model": model or "",
        "effort": effort or "",
        "ok": res.ok,
        "duration_ms": elapsed_ms,
        "reply": res.text[:200],
        "error": res.error or None,
    }


__all__ = [
    "AgentRunner",
    "AgyRunner",
    "BaseRunner",
    "ClaudeRunner",
    "CodexRunner",
    "DEFAULT_REGISTRY",
    "EventCallback",
    "OpencodeRunner",
    "RunEvent",
    "RunRequest",
    "RunResult",
    "RunUsage",
    "RunnerCapabilities",
    "RunnerRegistry",
    "ToolProbe",
    "build_default_registry",
    "test_runner_connection",
]
