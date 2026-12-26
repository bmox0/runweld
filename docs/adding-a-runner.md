# Adding a New CLI Agent Runner

Runweld dispatches agent roles (`scout`, `planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, `reporter`) through pluggable CLI runners in `src/runweld/runners/`. Built-in runners are `agy`, `claude`, `codex`, and `opencode`.

Adding another provider (for example `gemini` or a custom internal CLI) requires one module and one registration line.

For autonomous execution, the Runweld daemon supervises a worker in a separate local `hc` terminal per agent attempt. The runner owns the provider subprocess. Stream structured events so the worker log reflects provider activity. Return the final result to the worker. The Engine validates and applies it, including after a restart.

Advertise `supports_resume` only if the adapter can continue the exact `req.resume_session` with the current prompt and permissions. For providers with optional persistence, honor `req.persist_session` on a fresh invocation. Return the provider session ID in `RunResult`. Never pick a recent conversation based on the working directory. Parallel phases can share a worktree. See the [Codex example](../resources/references/CODEX.md) and [session rules](../resources/references/SESSIONS.md).

## 1. Implement `BaseRunner`

Create `src/runweld/runners/<provider>.py`:

```python
from __future__ import annotations

from typing import Any

from runweld.runners.base import (
    STREAM_LIMIT,
    BaseRunner,
    EventCallback,
    RunEvent,
    RunRequest,
    RunResult,
    RunUsage,
    RunnerCapabilities,
    clean_subprocess_env,
    notify_spawn,
    read_stream_line,
    resolve_binary,
    terminate_process_group,
)


class GeminiRunner(BaseRunner):
    name = "gemini"
    binary = "gemini"
    capabilities = RunnerCapabilities(
        efforts=("low", "medium", "high"),
        supports_resume=True,
        supports_readonly=True,
    )

    async def list_models(self, binary_override: str | None = None) -> dict[str, Any]:
        # Optional: override to power `runweld tools models <provider>`.
        # Return {"ok": True, "provider": self.name, "models": [...], "default_model": "...", "source": "..."}.
        return await super().list_models(binary_override)

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult:
        exe = resolve_binary(self.binary, req.binary_override)
        if not exe:
            return RunResult(ok=False, error=f"`{self.binary}` not found in PATH")
        # 1. Start subprocess with `start_new_session=True`, `limit=STREAM_LIMIT`,
        #    and `env=clean_subprocess_env(req.env)` so cancellation kills the process group,
        #    large JSON lines do not overflow StreamReader, and `HERDR_*` vars stay stripped.
        #    Call `notify_spawn(req, proc)` immediately so live PIDs/PGIDs are recorded in SQLite.
        # 2. Enforce `req.read_only` via the CLI's native sandbox/permission flag,
        #    honor `req.full_access`, `req.add_dirs`, and `req.system_prompt` when set,
        #    and when `req.no_tools` is true (e.g. `reporter`), disable all tools,
        #    repository probes, extra directories, and session reuse.
        # 3. Map `self.effort_for(req.effort)` and `req.model` to CLI flags.
        # 4. Read stdout safely with `await read_stream_line(proc.stdout)` (drains over-limit
        #    lines without losing subsequent output) and emit `on_event(RunEvent(...))`.
        # 5. Watch `req.cancel_event` and `req.timeout_seconds`; call `terminate_process_group(proc)`.
        # 6. Return `RunResult(ok=..., text=..., usage=RunUsage(...), session_id=...)`.
        ...
```

### `RunRequest` fields and streaming helpers

- **`req.system_prompt`**: optional system instructions passed separately from `req.prompt` when the CLI supports a dedicated system prompt flag (or prepended when it does not).
- **`req.full_access`**: grants full workspace write/command permissions when explicitly requested by the Engine (mutually exclusive with `req.read_only` and `req.no_tools`).
- **`req.add_dirs`**: extra directories outside `req.cwd` (such as `<task_dir>` or factory knowledge paths) that the runner should expose to the agent; ignore when `req.no_tools` is true.
- **`req.env`**: extra per-attempt environment variables merged via `clean_subprocess_env(req.env)`.
- **`BaseRunner.list_models(binary_override=None)`**: optional async hook used by `runweld tools models <provider>`; the base implementation returns `ok: False` until overridden.
- **`STREAM_LIMIT` and `read_stream_line(stream)`**: pass `limit=STREAM_LIMIT` (16 MiB) to `asyncio.create_subprocess_exec` and read lines with `read_stream_line()` so oversized tool outputs are drained cleanly without crashing the stream reader.

## 2. Register the Runner

Add it in `build_default_registry()` inside [src/runweld/runners/__init__.py](../src/runweld/runners/__init__.py):

```python
from runweld.runners.gemini import GeminiRunner

def build_default_registry() -> RunnerRegistry:
    reg = RunnerRegistry()
    reg.register(AgyRunner(), aliases=("antigravity",))
    reg.register(ClaudeRunner(), aliases=("claude-code",))
    reg.register(CodexRunner(), aliases=("openai",))
    reg.register(OpencodeRunner())
    reg.register(GeminiRunner())
    return reg
```

## 3. Configure and Verify

1. Run `runweld tools check` to confirm the binary and version are discovered, and `runweld tools models gemini` if you implemented `list_models()`.
2. Assign the provider to a tier in a factory preset or task run file, or to a role exception like `[executors.reviewer]` in `project.toml` or `<task>/run.toml`. Provide a model for that provider.
3. Add offline tests alongside `test/cli/test_stage2_runners.py` for fresh, resumed and read-only requests, cancellation and event delivery. To make a live read-only request, use `runweld tools test gemini --model <model>`. This probes the runner directly. Autonomous tasks also require `hc`.
