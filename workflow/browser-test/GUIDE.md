---
name: browser-test
description: Drive a real Chromium browser from the shell via `runweld review verify browser` for visual, functional, and WebSocket end-to-end verification.
---

# Browser Testing (`runweld review verify browser`)

Runweld bundles a zero-dependency Chromium CDP driver (`workflow/browser-test/tab.mjs`) exposed through `runweld review verify browser <command>`. Use it during Stage 6 (`review`) verification (`runweld help guide verify`) or manual debugging.

## Prerequisites

- Node.js and Chromium/Chrome available locally (`CHROME_PATH` overrides browser discovery).
- Browser state and captures default to `<task_dir>/artifacts/browser-test` (resolved automatically via `runweld task path browser-test` inside a task worktree).

## Core commands

```sh
runweld review verify browser open <url> [--width 1280] [--height 800]
runweld review verify browser goto <url>
runweld review verify browser viewport <width> <height>
runweld review verify browser click <selector>
runweld review verify browser type <selector> <text>
runweld review verify browser press <key>
runweld review verify browser wait <selector> [--timeout 5000]
runweld review verify browser text [selector]
runweld review verify browser html [selector]
runweld review verify browser eval "<js expression>"
runweld review verify browser shot <output.png> [--full]
runweld review verify browser console
runweld review verify browser network
runweld review verify browser close
```

## Electron and CDP attachment

For desktop Electron apps or any already-running Chromium instance launched with `--remote-debugging-port=<port>`, attach directly instead of launching a new browser:

```sh
runweld review verify browser attach "${RUNWELD_PORT:?}"
runweld review verify browser pages
runweld review verify browser wait '#app > *' --timeout 10000
runweld review verify browser shot <output.png>
runweld review verify browser console
runweld review verify browser down
```

- Prefer `runweld review verify browser` over any external `tab` binary so verification never depends on host-specific global scripts.
- Use `pages` when multiple windows or devtools targets exist, then `down` to detach cleanly without leaving stray sessions.
- Run `runweld review verify browser help` for all subcommands and flags.

## Verification rules

- Wait for real UI/DOM conditions (`wait <selector>`), never arbitrary sleeps.
- Capture screenshots at each width named in the plan (for example `1280x800` and `1920x1080`) into `<task_dir>/artifacts/captures/` (`runweld task path captures`).
- Inspect `console` and `network` after key flows to catch uncaught exceptions or failed requests.
- Always run `runweld review verify browser close` when verification finishes so no stray browser session remains open.
- For WebSocket / realtime checks, see [WEBSOCKETS.md](references/WEBSOCKETS.md).
