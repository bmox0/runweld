# Codex Runner

Runweld uses `codex exec --json` for autonomous Codex attempts. Each runs in a separate local herdr-core (`hc`) terminal supervised by the Runweld daemon. Interactive discovery stays in your native client.

## Checking and testing

Start `hc` and check the installed runners. The last command sends a live read-only test request to Codex.

```sh
hc server start
runweld tools check
runweld tools models codex
runweld tools test codex --model gpt-5.4
```

## Configuring Codex

Create a factory preset with Codex for both tiers and select it for the current project.

```sh
runweld profile add gpt \
  --primary gpt-6.3-astra --primary-provider codex --primary-effort high \
  --secondary gpt-6.2-sol --secondary-provider codex --secondary-effort high
runweld profile use gpt --project
```

Choose a model and effort supported by your installation. Check `runweld tools models codex` for available options.

## Sandboxing and isolation

`reviewer` and `judge` run in `workspace-write` (with Engine-enforced tracked-file and `HEAD` immutability). `scout`, `planner`, `prototyper`, `implementer`, `verifier` (including baseline verification), and `lander` request `danger-full-access` so they can run build, test, Git, or diagnostic commands without sandbox friction; the Engine still enforces key invariants (`prototyper` artifacts must reside strictly inside `<task>/artifacts/`, and baseline `verifier` must leave tracked repository files and `HEAD` unchanged). `reporter` runs tool-less (`read-only`) over recorded facts. A Git worktree separates changes but does not confine filesystem access. Use trusted repositories and check the approved commands and executors.

## Session reuse

The initial Codex invocation keeps a persistent thread for each implementation phase and a separate thread for sequential fixes and feedback rounds in the same task. Other fresh invocations use `--ephemeral`.

For a compatible retry, grant or follow-up, the runner uses `codex exec resume --json` with the specific thread ID and the current prompt on stdin. It sets the working directory on the subprocess and passes the sandbox through `-c sandbox_mode=...`. The selected model and effort still apply. Runweld checks the assignment scope, executor, permissions and grants before reusing context. It never selects a session by recency alone.

A saved result can be applied without resuming a conversation. Inspect interruptions with `runweld task status [TASK_ID] --details` and follow the reported next action.

Use `runweld help guide plan` or `runweld next --details` to inspect workflow stage guides directly from a terminal or external Codex session.
