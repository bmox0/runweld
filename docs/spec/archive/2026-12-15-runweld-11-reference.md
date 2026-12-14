# Runweld 11 command help, updates and review defaults

## Why

Operators need to know which daemon an update restarts and which executor will assess each revision. The command reference must include the execution daemon.

## Spec

~ distribution#command-help

`runweld help [PATH...]` and `runweld <PATH...> --help` produce identical help across all 26 top-level commands (17 base commands including `daemon` and 9 ordered stages), alongside `runweld help agents`, `runweld help guide <topic>`, and `runweld help role <name>`. Unknown command paths return a structured usage error naming the valid parent help command.

Why: Both humans and fresh agents need authoritative, discoverable command syntax and workflow guides directly from the installed binary.

Done: Compare both help forms across the command tree, including `daemon start|stop|status`. Verify that `runweld help agents`, all guides and all role cards resolve. Confirm unknown paths return exit code 2 with a recovery hint.

~ distribution#published-install

By default, the installer (`install.sh`) and CLI updater (`runweld update`) install an exact published stable release into `~/.local/lib/runweld/` and write the launcher to `~/.local/bin/runweld`. The updater restarts a running `runweld ui` daemon unless `--no-restart` is passed. The execution daemon has a separate lifecycle. A local checkout installs with `./scripts/install-runweld`. Failed lookups or corrupted downloads leave any existing installation intact.

Why: Reproducible installs ensure operators and servers run the exact same CLI code, prompts, and guides.

~ build#checks-and-review-first

Every review cycle runs the union of `[checks].full` and `[checks].required` bound to exact HEAD alongside independent code review. By default the initial review in cycle 1 uses primary, including on a small gate. Rechecks after a fix and reviews in later cycles use secondary. A reviewer override takes precedence. In autonomous `runweld run`, checks and review precede E2E verification. The Engine addresses eligible failures within the fix budget before dispatching the verifier.

Why: Running fast checks and code review first catches defects immediately and keeps E2E verification focused on a green build.

Done: Drive a normal gate through review. Verify full and required checks and the initial primary review precede E2E verification. Change HEAD and confirm earlier check and review coverage no longer suffices. Verify secondary handles the fix recheck and a subsequent feedback cycle unless the reviewer role overrides the default.
