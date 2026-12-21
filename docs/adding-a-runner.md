# Adding a New CLI Agent Runner

Runweld dispatches agent roles (`scout`, `planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, `reporter`) through pluggable CLI runners in `src/runweld/runners/`. Built-in runners are `agy`, `codex`, and `opencode`.

Adding another provider (for example `claude`, `gemini`, or a custom internal CLI) requires one module and one registration line.

For autonomous execution, the Runweld daemon supervises a worker in a separate local `hc` terminal per agent attempt. The runner owns the provider subprocess. Stream structured events so the worker log reflects provider activity. Return the final result to the worker. The Engine validates and applies it, including after a restart.

Advertise `supports_resume` only if the adapter can continue the exact `req.resume_session` with the current prompt and permissions. For providers with optional persistence, honor `req.persist_session` on a fresh invocation. Return the provider session ID in `RunResult`. Never pick a recent conversation based on the working directory. Parallel phases can share a worktree. See the [Codex example](../resources/references/CODEX.md) and [session rules](../resources/references/SESSIONS.md).

## 1. Implement `BaseRunner`

Create `src/runweld/runners/<provider>.py`:

```python
from __future__ import annotations

from runweld.runners.base import (
    BaseRunner,
    EventCallback,
    RunEvent,
    RunRequest,
    RunResult,
    RunUsage,
    RunnerCapabilities,
    clean_subprocess_env,
    notify_spawn,
    resolve_binary,
    terminate_process_group,
)


class MyRunner(BaseRunner):
    name = "mycli"
    binary = "mycli"
    capabilities = RunnerCapabilities(
        efforts=("low", "medium", "high"),
        supports_resume=True,
        supports_readonly=True,
    )

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult:
        exe = resolve_binary(self.binary, req.binary_override)
        if not exe:
            return RunResult(ok=False, error=f"`{self.binary}` not found in PATH")
        # 1. Start subprocess with `start_new_session=True` so cancellation kills the process group,
        #    and call `notify_spawn(req, proc)` immediately so live PIDs/PGIDs are recorded in SQLite.
        # 2. Enforce `req.read_only` via the CLI's native sandbox/permission flag,
        #    and when `req.no_tools` is true (e.g. `reporter`), disable all tools,
        #    repository probes, extra directories, and session reuse.
        # 3. Map `self.effort_for(req.effort)` and `req.model` to CLI flags.
        # 4. Stream stdout events via `on_event(RunEvent(...))`.
        # 5. Watch `req.cancel_event` and `req.timeout_seconds`; call `terminate_process_group(proc)`.
        # 6. Return `RunResult(ok=..., text=..., usage=RunUsage(...), session_id=...)`.
        ...
```

## 2. Register the Runner

Add it in `build_default_registry()` inside [src/runweld/runners/__init__.py](../src/runweld/runners/__init__.py):

```python
from runweld.runners.mycli import MyRunner

def build_default_registry() -> RunnerRegistry:
    reg = RunnerRegistry()
    reg.register(AgyRunner(), aliases=("antigravity",))
    reg.register(CodexRunner(), aliases=("openai",))
    reg.register(OpencodeRunner())
    reg.register(MyRunner())
    return reg
```

## 3. Configure and Verify

1. Run `runweld tools check` to confirm the binary and version are discovered.
2. Assign the provider to a tier in a factory preset or task run file, or to a role exception like `[executors.reviewer]` in `project.toml` or `<task>/run.toml`. Provide a model for that provider.
3. Add offline tests alongside `test/cli/stage2-runners.test.sh` for fresh, resumed and read-only requests, cancellation and event delivery. To make a live read-only request, use `runweld tools test mycli --model <model>`. This probes the runner directly. Autonomous tasks also require `hc`.
