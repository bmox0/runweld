---
name: verify
description: Execute Done scenarios end-to-end against the running application (browser, HTTP, simulator, or CLI) and record evidence-backed results.
---

# End-to-End Verification

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

Verification runs on the task's resolved `verifier` executor during Stage 5 (`review`), testing every automated (non-manual) Done case against the real running system at the exact reviewed HEAD (and skipping cleanly when all Done cases are manual).

## Setup and runtime

- Inspect `[runtime]` (`setup`, `dev`, `url`, `port`, `data_dir`) and `[checks]` via `runweld task config show [TASK_ID]`.
- Machine-local test credentials and environment variables come from `runweld project secrets` (`$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml`) and are injected into the runner environment automatically.
- For browser flows, drive a real browser via `runweld review verify browser <cmd>` (see `runweld help guide browser-test`).
- Save screenshots, logs, or command captures under `<task_dir>/artifacts/` (find the path with `runweld task path captures`).

## Recording outcomes

For each assigned Done case at the exact HEAD:

- **`passed`**: the real behavior matched expectations; attach the capture file or command evidence path.
- **`failed`**: the behavior diverged or errored; include exact detail and capture path.
- **`not-reached`**: the environment genuinely prevented executing the scenario; explain why clearly so the judge and human can see it.

- **Autonomous engine (`runweld run`):** return the structured JSON `results` array specified in your brief; the engine records every outcome and verifies every capture file exists.
- **Manual CLI mode:**
  ```sh
  runweld review verify result [TASK_ID] --cycle <N> --head <sha> --case <N> --outcome passed|failed|not-reached [--capture <path>] [--detail "..."] [--width <px>]
  ```
