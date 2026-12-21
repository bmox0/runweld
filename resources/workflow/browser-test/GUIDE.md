---
name: browser-test
description: Drive a real Chromium browser from the shell via `runweld review verify browser` for visual, functional, and WebSocket end-to-end verification.
---

# Browser Testing (`runweld review verify browser`)

Runweld bundles a Chromium driver using Playwright and CDP (`workflow/browser-test/tab.mjs`) exposed through `runweld review verify browser <command>`. Use it during Stage 5 (`review`) verification (`runweld help guide verify`) or manual debugging.

## Prerequisites

- Use Node.js with global WebSocket support, Playwright and a Chromium browser. Set `TAB_BROWSER` to override browser discovery. The driver also finds Playwright in the npm cache after `npx playwright@latest --version`.
- The driver stores state in `TAB_OUT` and screenshots in its `shots/` subdirectory. It defaults to the task’s `artifacts/browser-test/` when available, otherwise the machine-local browser-test directory.
- Keep `TAB_PROFILE`, temporary project copies and their dependencies outside the task's artifacts directory. Put captures and other evidence you want to publish under artifacts and record the capture path for the corresponding verification step.

## Core commands

```sh
runweld review verify browser up <url>
runweld review verify browser goto <url>
runweld review verify browser size 1280x800
runweld review verify browser click <selector>
runweld review verify browser fill <selector> <text>
runweld review verify browser press <key>
runweld review verify browser wait <selector> [--timeout 5000]
runweld review verify browser text <selector>
runweld review verify browser eval "<js expression>"
runweld review verify browser shot <name> [--full]
runweld review verify browser logs --errors
runweld review verify browser net
runweld review verify browser down
```

## Electron and CDP attachment

For desktop Electron apps or any already-running Chromium instance launched with `--remote-debugging-port=<port>`, attach directly instead of launching a new browser:

```sh
runweld review verify browser attach "${RUNWELD_PORT:?}"
runweld review verify browser pages
runweld review verify browser wait '#app > *' --timeout 10000
runweld review verify browser shot <name>
runweld review verify browser logs --errors
runweld review verify browser down
```

- Prefer `runweld review verify browser` over any external `tab` binary so verification never depends on host-specific global scripts.
- Use `pages` when multiple windows or devtools targets exist, then `down` to detach cleanly without leaving stray sessions.
- Run `runweld review verify browser help` for all subcommands and flags.

## Scenario receipts

`runweld review verify browser run <file.mjs>` loads a default async function receiving `{page, step, expect, net, errors, shot, size}`. A thrown assertion or a returned `FAILED` result fails the step and makes the command exit nonzero. Unavailable steps and diagnostic `--only` runs yield not-reached when no failure was found. Declare steps that can run without a blocked prerequisite, including cleanup, with `step(name, fn, {independent: true})`. Save each observation and capture and submit the ordered receipt as described in the [verification guide](../verify/GUIDE.md).

## Verification rules

- Wait for real UI/DOM conditions (`wait <selector>`), never arbitrary sleeps.
- Capture screenshots at each width named in the plan (for example `1280x800` and `1920x1080`) and record the path printed by `shot`.
- Inspect `logs` and `net` after key flows to catch uncaught exceptions or failed requests.
- Always run `runweld review verify browser down` when verification finishes so no stray browser session remains open.
- For WebSocket / realtime checks, see [WEBSOCKETS.md](references/WEBSOCKETS.md).
