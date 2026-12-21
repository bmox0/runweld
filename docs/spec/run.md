# The Run File

About: Configuration hierarchy (`factory.toml`, `project.toml`, `<task>/run.toml`), executor profiles, isolation, and mandatory checks.

## config-hierarchy

Every new task initializes `<task>/run.toml` by merging `factory.toml` defaults (including the selected executor profile), `projects/<slug>/project.toml` overrides, and any `task start` CLI overrides, and records the Runweld CLI release used to start the task. Existing tasks keep their frozen snapshot after `plan approve` even when shared factory or project configuration later changes.
Why: Shared defaults evolve smoothly for new tasks while in-flight and historical tasks stay reproducible under the exact terms approved for them.
Done: Start task A, approve its plan, change checks and executors in `project.toml`, and start task B; verify task B inherits the new configuration while task A retains its frozen `run.toml`.

## onboarding-preview

Choose a registered factory before onboarding. `runweld project onboard --factory <name> --check --json` reports `discovered_checks` and `pending` setup, including missing executor settings, without registering a project. Applying onboarding creates the project configuration under `<factory>/projects/<slug>/` and registers the checkout in `runweld.db`.
Why: Operators confirm what commands and models Runweld will execute before linking a repository.
Done: Run `runweld project onboard --factory <name> --check --json` in an unlinked repo, verify the project remains unregistered, then run `runweld project onboard --factory <name>` and confirm zero changes in the target checkout.

## executor-profiles-and-roles

Only factories define named presets. Every selected configuration uses a complete Primary and Secondary pair with independent providers, models and optional effort. Reject incomplete or unsupported formats. A provider change requires a matching explicit model. Reporter dispatch and retries follow the task’s resolved assignments.
Why: One validated representation keeps previews and dispatch consistent.
Done: Choose a mixed preset → independent providers and effort survive reload. Replace Secondary → all its inherited roles change together. Invalid pairs leave existing settings intact.
Done: Refine checks, environment, E2E and finish during planning → summary and review show changes without repeating executor selection. Reject stale approval. Freeze the reviewed revision and retry on the same assignments.
Done: Start with empty state → initialize a factory, add a preset, onboard a project and launch a task. Reset a draft exception → restore inheritance. Supply an obsolete executor shape → validation fails before dispatch without conversion or fallback.

## approval-freezes-run

`<task>/run.toml` remains editable through `clarify`, `prototype`, and `plan`, and is validated by `runweld task config check` and `runweld plan review`. Approving the plan (`runweld plan approve --revision <rev> --by <name> --words "<approval>"` or `runweld approve --revision <rev>`) atomically approves `<task>/spec.md`, saves an immutable revision snapshot (`spec.md`, `plan.md`, `summary.md`, `run.toml`, `metadata.json`) under `<task>/revisions/<rev>/`, and freezes `run.toml` into task state; modifying `run.toml`, `plan.md`, `summary.md`, or `spec.md` afterward invalidates the revision until explicitly reviewed and reapproved.
Why: Human approval binds both what is being built and how it will be executed, verified, and merged, and immutable revision snapshots preserve history for future retrospectives.
Done: Edit `<task>/run.toml` before `plan approve` and verify `plan review` updates the revision hash; verify changing a finish target or check command invalidates a previously computed revision; verify each approval writes `<task>/revisions/<rev>/` untouched by later edits or `runweld prune`.

## workspace-isolation

By default (`[runtime].workspace = "worktree"`), `runweld task start` creates a dedicated task branch (`runweld/<id>`) and external worktree under `$RUNWELD_STATE_DIR/trees/<factory>/<slug>/<id>`. Setting `--workspace branch` (or `[runtime].workspace = "branch"`) runs directly on the task branch inside the checkout. When `[runtime].env_files` lists repository-relative files (rejecting path traversal), Runweld copies them from the source checkout into the new worktree.
Why: Dedicated external worktrees let multiple tasks run concurrently without stepping on each other or leaving untracked files in the main checkout, while branch mode remains available for single-tree setups.
Done: Start two concurrent worktree tasks in one repository (with `.env` in `env_files`) and verify each gets its own branch, worktree, and copied `.env`, while `../secret.env` is rejected.

## port-and-data-dir

When `[runtime].port = true` or `[runtime].data_dir = true`, `runweld task setup` (and `build start`) allocates a free local TCP port (`RUNWELD_PORT`) and/or isolated data directory (`RUNWELD_DATA_DIR`) per task and passes them, together with `RUNWELD_WORKTREE`, `RUNWELD_TASK_PATH`, `RUNWELD_SOURCE_CHECKOUT`, `RUNWELD_FACTORY_PATH`, `RUNWELD_PROJECT_KEY`, and machine-local env entries, into `[runtime].setup`.
Why: Parallel tasks of the same project need independent runtime ports and data stores so their dev servers and tests do not collide.
Done: Start two tasks with `port = true` and `data_dir = true` while a port is occupied; verify each task receives a distinct free port and existing data directory and `task setup --preview` displays them without executing setup.

## local-secrets

Machine-local test accounts and environment variables live in `$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml` with file mode `0600`, initialized by `runweld project secrets --init` and never committed to factory or target repositories. Keychain or external pointer values written in config are passed through literally and never resolved into task state or briefs.
Why: Credentials stay local to the operator's machine and never leak into Git repos or saved task artifacts.
Done: Initialize local secrets with `runweld project secrets --init`, confirm file mode is `0600`, and verify briefs preserve pointer strings literally without expanding secrets into stored files.

## mandatory-checks

Every command listed in `[checks].required` must run and exit `0` at the current review HEAD before the task can pass verification or reach `judge` — even when a command appears only in `[checks].required` and is omitted from `[checks].full`. Neither the coordinator nor the judge may waive a missing or failing required check.
Why: Mandatory project checks establish a non-negotiable quality bar across all runs and operators.
Done: Configure a command in `[checks].required` that is absent from `[checks].full`; verify `checks_satisfied()` treats it as unsatisfied until executed and recorded with exit code `0` at HEAD, and verify autonomous `runweld run` executes the union of `full` and `required`.
Done: Record a failing required check and verify `judge verdict pass` is refused until the failure is fixed and re-recorded green at the new HEAD.

## e2e-within-run-config

End-to-end verification sets up only what the task's approved `run.toml` and machine-local secrets provide. Any Done case requiring unavailable credentials, devices, or external services is recorded as `not-reached` with an explicit `--detail` explanation rather than blocking mid-run or fabricating a pass.
Why: Autonomous runs should surface genuine environment gaps clearly to the judge and human reviewer without stalling interactively.
Done: Record a `not-reached` outcome via `runweld review verify result` with `--detail "needs SSO account"` and confirm it is rejected without `--detail` and surfaced clearly in status, judge brief, and human-gate review.

## task-model-tiers

Presets and one-off pairs assign Planner, Judge and Reviewer Full to Primary. Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta use Secondary. Task exceptions override project exceptions. One Reviewer exception covers both ranges. Resetting a draft exception restores inheritance. Approval binds both groups and every exception.
Why: Changing a group updates every inheriting role while retaining deliberate exceptions.
Done: Select GPT → Planner, Judge and Reviewer Full use Astra. Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta use Sol. First dispatch agrees with the preview.
Done: Choose a mixed preset → independent providers and effort survive reload. Replace Secondary → all its inherited roles change together. Invalid pairs leave existing settings intact.
Done: Change an executor in the draft → show the difference and wait, even when only one assignment changed. Change only project defaults → existing task stays pinned. Re-select → the next agent uses the new assignment.
Done: Start with empty state → initialize a factory, add a preset, onboard a project and launch a task. Reset a draft exception → restore inheritance. Supply an obsolete executor shape → validation fails before dispatch without conversion or fallback.

## tier-preview

Before dispatch, `task executors`, `plan review` and the read-only dashboard show all nine roles for a tiered task. Reviewer has Full and Delta lines. Each line shows role and mode where applicable, original tier in brackets, effective model, optional effort in parentheses and an explicit `· override` marker only for an exception. Provider and exact model IDs remain inspectable. Plan review describes the candidate. Effective views follow the approved snapshot after approval and distinguish drift. Worker history reflects actual dispatch.
Why: Operators need to know what will run, including which settings will follow future tier edits.
Done: Override Reviewer with the Full model -> both lines show that model and the marker, with Primary on Full and Secondary on Delta. Reset -> both markers disappear. Omitted effort has no empty brackets.
Done: Edit a tier after approval -> the candidate preview changes, effective assignments and recorded attempts stay unchanged.

## executor-selection

Before dispatch, resolve task selection, project selection or an unambiguous chat-provider choice. Surface unresolved choices without launching agents. Retain resolved assignments until explicitly changed and show differences before using changed settings.
Why: Preparation must use the intended models even after a restart.
Done: Offer GPT and Gemini to a Codex chat → GPT is the unique match. Add GPT Economy → one choice is requested. Without a reliable match ask once. An explicit project choice works. A task choice wins without changing the project.
Done: Leave selection unresolved → preparation, messages, automatic transitions, imported plans and recovered requests create zero agent attempts. Select once and resume → no repeated question or duplicate attempt.
Done: Change an executor in the draft → show the difference and wait, even when only one assignment changed. Change only project defaults → existing task stays pinned. Re-select → the next agent uses the new assignment.
