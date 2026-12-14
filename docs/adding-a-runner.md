# Adding a New CLI Agent Runner

Runweld dispatches agent roles (`planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, `manager`) through pluggable CLI runners in `src/runweld/runners/`. Built-in runners are `agy`, `codex`, and `opencode`.

Adding another provider (for example `claude`, `gemini`, or a custom internal CLI) requires one module and one registration line.

For autonomous execution, Runweld starts each attempt in a local `hc` terminal. The runner owns the provider subprocess and its structured events and result. Advertise `supports_resume` only if the runner can pass the supplied `req.resume_session` to the provider with the current request and permissions. Runweld selects compatible sessions within each task's implementation scopes.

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
        # 2. Enforce `req.read_only` via the CLI's native sandbox/permission flag.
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
2. Assign the provider in `factory.toml`, `project.toml`, or `<task>/run.toml` (either under `[executors.primary]`/`[executors.secondary]` or a role override like `[executors.reviewer]`).
3. Test with `runweld tools test mycli --model <model>` and add an offline stub test alongside `test/cli/stage2-runners.test.sh`.
