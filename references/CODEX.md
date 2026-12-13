# Codex Runner

Runweld includes a built-in `codex` CLI runner (`codex exec --json`) for both interactive planning sessions and autonomous build, review, verify, judge, and land workers.

## Checking and testing

Verify that `codex` is available and authenticated before starting tasks:

```sh
runweld tools check
runweld tools test codex --model gpt-5.4
```

## Configuring Codex

Assign Codex as a factory default or named profile:

```sh
runweld admin profile add codex \
  --primary-provider codex --primary-model gpt-5.4 --primary-effort high \
  --secondary-provider codex --secondary-model gpt-5.4-mini --secondary-effort medium \
  --default
```

Supported reasoning efforts for `codex`: `low`, `medium`, `high`, `xhigh`.

## Sandboxing and isolation

Runweld selects the Codex sandbox per role automatically:

- Read-only roles (`reviewer`, `judge`, `manager`) run with `-s read-only`.
- Writable roles (`implementer`, `verifier`, `lander`, `planner`, `prototyper`) run inside the isolated task worktree with task and factory paths attached.
- Each worker runs in its own process group so timeouts and `Stop` terminate the full process tree cleanly.

Use `runweld help guide plan` or `runweld next --details` to inspect workflow stage guides directly from a terminal or external Codex session.
