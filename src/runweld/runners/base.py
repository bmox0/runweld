"""Extensible CLI agent runner protocol, process-group isolation, and registry."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import signal
from typing import Any, Awaitable, Callable, Protocol

STREAM_LIMIT = 16 * 1024 * 1024  # 16 MiB asyncio StreamReader line limit


@dataclass(frozen=True)
class RunnerCapabilities:
    efforts: tuple[str, ...] = ()
    supports_resume: bool = False
    supports_readonly: bool = True


@dataclass
class RunUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0

    def add(self, *, input_tokens: int = 0, output_tokens: int = 0, cached_tokens: int = 0) -> None:
        self.input_tokens += max(0, int(input_tokens))
        self.output_tokens += max(0, int(output_tokens))
        self.cached_tokens += max(0, int(cached_tokens))


@dataclass
class RunEvent:
    kind: str  # text | thinking | tool | tool_result | usage | session | status | error
    text: str = ""
    detail: str = ""
    tool_id: str = ""
    ok: bool | None = None
    delta: bool = False
    data: dict[str, Any] = field(default_factory=dict)


EventCallback = Callable[[RunEvent], None]


@dataclass
class RunRequest:
    prompt: str
    cwd: Path
    system_prompt: str = ""
    model: str | None = None
    effort: str | None = None
    read_only: bool = False
    no_tools: bool = False
    full_access: bool = False
    add_dirs: list[str] = field(default_factory=list)
    resume_session: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 1800.0
    binary_override: str | None = None
    cancel_event: asyncio.Event | None = None
    on_spawn: Callable[[int, int], None] | None = None
    persist_session: bool = False


@dataclass
class RunResult:
    ok: bool
    text: str = ""
    usage: RunUsage = field(default_factory=RunUsage)
    session_id: str = ""
    error: str = ""
    stopped: bool = False
    timed_out: bool = False
    exit_code: int | None = None


@dataclass
class ToolProbe:
    name: str
    binary: str
    available: bool
    path: str | None = None
    version: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "binary": self.binary,
            "available": self.available,
            "path": self.path,
            "version": self.version,
            "error": self.error,
        }


class AgentRunner(Protocol):
    name: str
    binary: str
    capabilities: RunnerCapabilities

    def effort_for(self, effort: str | None) -> str | None: ...

    async def probe(self, binary_override: str | None = None) -> ToolProbe: ...

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult: ...


_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?")


def clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env):
        if k.startswith("HERDR_"):
            env.pop(k, None)
    if extra:
        for k, v in extra.items():
            env[str(k)] = str(v)
    return env


def resolve_binary(default_name: str, override: str | None = None) -> str | None:
    candidate = (override or "").strip() or default_name
    if "/" in candidate:
        p = Path(candidate).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(candidate)


async def read_stream_line(stream: asyncio.StreamReader) -> bytes:
    """Read one line safely; if a line exceeds the stream limit, drain it without losing subsequent lines."""
    discarding = False
    while True:
        try:
            line = await stream.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            return b"" if discarding else exc.partial
        except asyncio.LimitOverrunError as exc:
            discarding = True
            if exc.consumed > 0:
                await stream.readexactly(exc.consumed)
            else:
                await stream.read(1)
            continue
        if discarding:
            discarding = False
            continue
        return line


def notify_spawn(req: RunRequest, proc: asyncio.subprocess.Process) -> None:
    """Report spawned subprocess PID and process-group ID to the orchestrator."""
    if req.on_spawn is None or proc.pid is None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    try:
        req.on_spawn(int(proc.pid), int(pgid))
    except Exception:
        return


def kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except ProcessLookupError:
            return


async def terminate_process_group(proc: asyncio.subprocess.Process, grace: float = 2.0) -> None:
    if proc.returncode is not None:
        return
    kill_process_group(proc)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
        return
    except asyncio.TimeoutError:
        pass
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        pass


async def probe_binary(name: str, binary: str, override: str | None = None) -> ToolProbe:
    found = resolve_binary(binary, override)
    if not found:
        return ToolProbe(name=name, binary=binary, available=False, error=f"`{override or binary}` not found in PATH")
    try:
        proc = await asyncio.create_subprocess_exec(
            found,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=clean_subprocess_env(),
            start_new_session=True,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except asyncio.TimeoutError:
            await terminate_process_group(proc)
            return ToolProbe(name=name, binary=binary, available=True, path=found, error="version check timed out")
        text = f"{out_b.decode('utf-8', 'replace')}\n{err_b.decode('utf-8', 'replace')}".strip()
        m = _VERSION_RE.search(text)
        ver = m.group(0) if m else (text.splitlines()[0][:60] if text else None)
        return ToolProbe(name=name, binary=binary, available=True, path=found, version=ver)
    except OSError as exc:
        return ToolProbe(name=name, binary=binary, available=False, path=found, error=str(exc))


class BaseRunner:
    name: str = ""
    binary: str = ""
    capabilities: RunnerCapabilities = RunnerCapabilities()

    def effort_for(self, effort: str | None) -> str | None:
        if not effort:
            return None
        val = effort.strip().lower()
        return val if val in self.capabilities.efforts else None

    async def probe(self, binary_override: str | None = None) -> ToolProbe:
        return await probe_binary(self.name, self.binary, binary_override)

    async def list_models(self, binary_override: str | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "provider": self.name,
            "models": [],
            "default_model": "",
            "source": "none",
            "error": f"model discovery is not implemented for {self.name or 'this runner'}",
        }


class RunnerRegistry:
    """Extensible provider runner registry (supports custom third-party runners)."""

    def __init__(self) -> None:
        self._runners: dict[str, AgentRunner] = {}
        self._aliases: dict[str, str] = {}

    def register(self, runner: AgentRunner, *, aliases: tuple[str, ...] = ()) -> None:
        key = runner.name.strip().lower()
        self._runners[key] = runner
        for alias in aliases:
            self._aliases[alias.strip().lower()] = key

    def normalize(self, provider: str) -> str:
        key = (provider or "").strip().lower()
        return self._aliases.get(key, key)

    def get(self, provider: str) -> AgentRunner | None:
        return self._runners.get(self.normalize(provider))

    def list_names(self) -> list[str]:
        return sorted(self._runners.keys())

    def describe_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in self.list_names():
            r = self._runners[name]
            out.append(
                {
                    "name": r.name,
                    "binary": r.binary,
                    "efforts": list(r.capabilities.efforts),
                    "supports_resume": r.capabilities.supports_resume,
                    "supports_readonly": r.capabilities.supports_readonly,
                }
            )
        return out

    async def probe_all(self, overrides: dict[str, str] | None = None) -> list[ToolProbe]:
        ov = overrides or {}
        tasks: list[Awaitable[ToolProbe]] = [probe_binary("git", "git", ov.get("git"))]
        for name in self.list_names():
            tasks.append(self._runners[name].probe(ov.get(name)))
        return list(await asyncio.gather(*tasks))
