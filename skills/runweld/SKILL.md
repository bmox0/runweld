---
name: runweld
description: Drive the Runweld Agent Factory from your native AI terminal — onboard repos with zero repo footprint, run Clarify and Prototype with durable state, delegate Spec/Plan/Build/Review/Judge/Land to the autonomous Engine in Herdr, and monitor or stop tasks cleanly across sessions.
---

# Runweld

> **The engine drives the workflow. The human makes decisions. The dashboard shows the truth.**

This skill is the thin operating contract between your native AI terminal, the human, and the Runweld Engine. Never duplicate stage checklists from memory — always read live routing, durable context, and verbatim stage guides from `runweld next [TASK_ID] --details --json`, `runweld help agents`, and `runweld help guide <topic>`.

## Non-Negotiable Rules

1. **Engine owns routing at every stage (including Clarify & Prototype).** Start every turn, task, or resume by running `runweld next [TASK_ID] --details --json` and follow the returned `stage`, `actions`, and `context`. Never make the human remind you what comes next.
2. **Zero target-repo footprint.** Never create Runweld files, configs, drafts, `.runweld/`, or `.gitignore` edits inside the target repository. Factory files live under `<factories_root>/<factory>/` and task/worktree files live under `$RUNWELD_STATE_DIR`. Only product code and product docs (`docs/spec/`, `CONTEXT.md`, `docs/adr/`) belong inside the task worktree.
3. **Session-switch durability.** Never rely on chat history alone. Persist every clarifying question (including the `--context` proposal and `--option` choices shown to the human), human answer, settled agreement, prototype artifact, trade-off decision, and handoff into Runweld immediately (`runweld clarify save`, `runweld prototype save`, `runweld build decision`, `runweld handoff`). Never store bare `"yes"` / `"да"` as a standalone answer — always store the concrete settled decision with self-contained `--context` (and optional verbatim `--words`). Any fresh native session must be able to run `runweld next [TASK_ID] --details --json` and restore 100% of context.
4. **Never bypass human gates.** Never fabricate approval or skip a checkpoint. Capture the human's actual name and words (`--by`, `--words`) on every approval or skip, and pass the exact live `--revision` hash when approving `plan` or `human-gate`.
5. **Delegate autonomous stages to the Engine.** Do not manually draft `spec.md`, author `plan.md`, or run build/review/judge phases unless the human explicitly asks. Launch them via `--detach` so the Runweld Engine executes in **Herdr** (`herdr` native tabs/panes or `hc`, falling back to a detached background process).
6. **Read-only dashboard.** `runweld ui` is strictly read-only. Share its link (`context.dashboard_url` or `runweld ui status --json`) so the human can inspect status, HTML prototypes, diffs, review guides, and E2E screenshots; execute all state transitions from the terminal.

---

## Commands

### 1. `/runweld onboard` — Factory & Project Onboarding

Zero target-repo footprint. Stay strictly within Runweld's public CLI (never read Runweld installation source files). Execute from the target Git repository root:

1. **Discover Runweld capabilities & existing setup:**
   - `runweld factory list --json`
   - `runweld project schema --json` (authoritative fields for `project.toml`/`run.toml`, `RUNWELD_PORT` & `RUNWELD_DATA_DIR`, `.env` copying, APFS CoW `node_modules`, and `checks.build` semantics)
   - For web or Electron UI apps: `runweld review verify browser help` (always prefer Runweld's built-in `runweld review verify browser` CDP driver — including `attach <port>` for Electron — over external `tab` binaries).
2. **Choose or create a factory:** ask the human which registered factory to use, whether to clone an existing factory repo (`runweld factory clone <name> <url>`), or whether to create a new factory (e.g., `personal` or `work`).
3. **Discover real providers & models (never make the human guess IDs):** if initializing a new factory, run `runweld tools check --json` and `runweld tools models <provider> --json` for available runners so the human chooses real model IDs and optional reasoning efforts. Initialize with:
   ```sh
   runweld factory init <name> \
     --primary-provider <p> --primary-model <m> [--primary-effort <e>] \
     --secondary-provider <p2> --secondary-model <m2> [--secondary-effort <e2>]
   ```
4. **Inspect & verify the repository:** run `runweld project onboard --factory <name> --check --json` and review `pending` and `discovered_checks`. If the factory already defines the project, use `runweld project link --factory <name>` and skip step 5. Otherwise examine build, lint/typecheck, test, isolated dev/Electron launch (using `RUNWELD_PORT` / `RUNWELD_DATA_DIR`), E2E verification, `.env*` files, and target finish branch/strategy. Run candidate check commands and isolated launch/CDP attachment locally to verify they pass before saving them.
5. **Onboard via CLI flags (no ad-hoc TOML scripting needed):**
   ```sh
   runweld project onboard --factory <name> \
     [--phase-check CMD ...] [--full-check CMD ...] [--required-check CMD ...] [--build CMD] \
     [--setup CMD | --no-setup] [--port] [--data-dir] [--workspace worktree|branch] \
     [--env-file PATH ...] [--dev CMD] [--url URL] [--e2e CMD] \
     [--finish-how ff-only|no-ff|merge-request] [--finish-target main] \
     [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch]
   ```
6. **Knowledge hygiene:**
   - Ensure `<factory>/projects/<slug>/AGENTS.md` is a symlink to `<repo>/AGENTS.md` when the repo has one (never leave a stale copy).
   - Populate `<factory>/projects/<slug>/knowledge.md` with discovered architecture, doc pointers, and verification gotchas not already in `AGENTS.md`.
7. **Secrets hygiene:** NEVER dump empty or guessed env variables into `local/*.toml`. Only run `runweld project secrets --init` when local machine-only test credentials are genuinely required, and never print secret values.
8. **Validate & finish:** run `runweld project validate --json` until `ok: true`, then display `runweld project show` and the read-only dashboard URL (`runweld ui status --json`, or suggest `runweld ui start`).

---

### 2. `/runweld <goal>` — Start & Drive a Task End-to-End

1. **Check project onboarding:** run `runweld next --json`. If the repo is not yet onboarded, offer `/runweld onboard` first.
2. **Create the task:** derive a short lowercase slug and run:
   ```sh
   runweld task start <slug> --goal "<goal>" [--bug] --json
   ```
3. **Route with the Engine:** immediately run `runweld next <id> --details --json` and follow the stage loop below.

#### Stage 1: Clarify / Bug Reproduction (Native Agent + Durable State)

- Start with `runweld clarify start <id>` (or `runweld clarify bug start <id>` for bug tasks; bug tasks cannot skip Stage 1).
- Explore the codebase in the task worktree and inspect existing rules (`runweld spec list`).
- Ask crisp clarifying questions (1–3 at a time) and **persist immediately** with self-contained context:
  - Open questions (include the Markdown proposal/context shown to the human and optional choices):
    ```sh
    runweld clarify save <id> --context "<Markdown proposal/context shown to human>" \
      [--option "<Choice A>" --option "<Choice B>"] --question "<crisp question>"
    ```
  - Answered Q&A in one step (never store bare `"yes"`/`"да"` without context — record the concrete settled decision in `--answer` and the proposal in `--context`):
    ```sh
    runweld clarify save <id> --context "<proposal/context>" [--option "<Choice A>" --option "<Choice B>"] \
      --question "<crisp question>" --answer "<settled decision>" --result "<settled summary>"
    ```
  - Clear previously saved open questions once answered (preserves their stored `context` & `options` in archived Q&A):
    ```sh
    runweld clarify save <id> --clear-questions --answer "<settled decision>" --result "<settled summary>"
    ```
  - (Use `runweld clarify bug save` with the same `--context`, `--option`, `--question`, `--answer`, and `--result` flags for bug tasks; reproduce on base commit and save the failing red-test patch under `<task_dir>/artifacts/`.)
- When requirements (or root cause + reproduction command + red patch) are confirmed by the human:
  - Feature: `runweld approve <id> --by "<Human>" --words "<human words>"` (writes durable `handoff.md` and advances to `prototype`).
  - Bug: `runweld approve <id> --command "<cmd>" --artifact <path> --by "<Human>" --words "<human words>" --detach` (writes `handoff.md`, skips `prototype`, and starts the Engine in Herdr to draft `spec.md`).

#### Stage 2: Prototype (Native Agent + Durable State)

- Run `runweld next <id> --details --json` and ask the human whether to build a throwaway prototype or skip.
- **Skip:** `runweld skip <id> --by "<Human>" --words "<human words>" --detach` -> Engine takes over in Herdr to draft and validate `spec.md`.
- **Build prototype:**
  1. `runweld prototype start <id>`
  2. Write a throwaway HTML or logic artifact under `<task_dir>/artifacts/` and persist via:
     ```sh
     runweld prototype save <id> --artifact <path> [--context "<variant summary/context>"] \
       [--option "<Variant A>" --option "<Variant B>"] [--question "<crisp question>"] --result "<notes>"
     ```
  3. Share the read-only dashboard preview URL (`context.dashboard_url` / `runweld ui status --json`).
  4. Once the human selects a variant: `runweld approve <id> --artifact <path> --by "<Human>" --words "<human words>" --detach` -> Engine takes over in Herdr to draft `spec.md`.

#### Stages 3–7: Spec -> Plan -> Build -> Review -> Judge -> Land (Autonomous Engine in Herdr)

Let the Engine execute these stages detached (`--detach` automatically selects native **Herdr** (`herdr`) tabs/panes or `herdr-core` (`hc`) when running, falling back to a detached background process).

> **Yield immediately after `--detach`:** After launching `--detach` into Herdr, immediately reply to the human with the Herdr pane ID (`herdr_terminal`) and the read-only dashboard URL (`context.dashboard_url`), and **yield control immediately**. NEVER sit in a `sleep` polling loop checking `task status` while the Engine runs in Herdr — Herdr sends a native notification (`herdr notification show`) when human input is needed, and the human can resume anytime with `/runweld resume <id>`.

- **Spec Approval:** summarize `<task>/spec.md` (or `--none` rationale) for the human. On confirmation:
  ```sh
  runweld approve <id> --by "<Human>" --words "<human words>" --detach
  # or if no lasting product rules change:
  runweld approve <id> --none --reason "<why>" --by "<Human>" --words "<human words>" --detach
  ```
  Engine automatically drafts and compiles `plan.md` + `summary.md`.
- **Plan Approval:** summarize `plan.md` phases, file territories, Done cases, and executors. On confirmation, pass the exact live `plan_revision`:
  ```sh
  runweld approve <id> --revision <plan_revision> --by "<Human>" --words "<human words>" --detach
  ```
  Engine autonomously runs Build (auto-granting non-conflicting `needs_grant` paths) -> Checks -> Review -> Fixes -> E2E Verify -> Judge -> Land in Herdr until `human-gate` (or a judge question / blocker).
- **Decisions (Build / Review):** record reversible coordinator or human trade-off decisions with full self-contained context — **never** put bare `"yes"` / `"да"` without `--context` (capture verbatim human confirmation separately in `--words`):
  ```sh
  runweld build decision <id> --from <src> --context "<problem/evidence/affected paths>" \
    --question "<decision question>" --answer "<settled decision>" \
    --why "<rationale>" --cost "<cost if wrong>" [--words "<human words>"]
  ```
- **Judge Question:** relay the exact question to the human; once answered:
  ```sh
  runweld judge answer <id> --text "<human answer>" --run --detach
  ```
- **Max Auto-Rounds / Blocker:** explain the exact blocker and wait for explicit human direction. Never bypass caps silently. On explicit consent to grant one more round:
  ```sh
  runweld run <id> --grant-round --detach
  ```

#### Stages 8–9: Human Gate & Finish

- Present a concise summary of landed changes, check results, E2E verification, Judge verdict, and the **read-only dashboard link** (for inspecting diffs, acceptance guide, and screenshots).
- **If the human accepts:**
  ```sh
  runweld approve <id> --revision <human_gate_revision> --by "<Human>" --words "<human words>"
  runweld finish apply <id>
  ```
  (If `finish.how = "merge-request"`, follow the printed PR/MR instructions, then run `runweld finish link <url> <id>` and `runweld finish confirm <id>` once merged.)
- **If the human requests changes:** record each feedback item via `runweld human-gate note add <id> --text "..." --cause <cause>`, then start a detached feedback round:
  ```sh
  runweld build round start <id> --run --detach
  ```

---

### 3. `/runweld status`, `/runweld resume [ID]`, `/runweld stop [ID]`

- **`/runweld status`:** run `runweld task list --all --json` (or `runweld next --json`) and `runweld ui status --json`. Group tasks by canonical state — **Waiting on you**, **Running**, **Blocked**, **Idle**, **Completed**, **Cancelled** — and display active Herdr terminal names and the read-only dashboard URL.
- **`/runweld resume [ID]`:** run `runweld next [ID] --details --json` to restore complete durable context (`goal`, `discovery` Q&A, `decisions`, `handoff_md`, `actions`, `dashboard_url`) and immediately continue from the exact current checkpoint. If you need to checkpoint context mid-stage before switching sessions, run `runweld handoff <id> --text "..." --summary "..."`.
- **`/runweld stop [ID]`:** run `runweld stop <id> --json`. This gracefully stops only that task's processes and Herdr terminal, transitions it to `Idle`, leaves all sibling tasks untouched, and allows clean resumption later via `runweld run <id> --detach`.
