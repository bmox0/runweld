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

Runweld resolves an optional base `[executors.default]` and nine explicit named agent roles (`scout`, `planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, `reporter`). Without task tiers, every role inherits `[executors.default]` unless explicitly overridden (or all nine roles are configured explicitly), with zero hidden tier or cycle-based switching. Legacy `[executors.primary]` and `[executors.secondary]` tables and unknown role names are rejected on active config validation with a migration hint, while read-only inspection tolerates frozen historical snapshots. Named profiles live under `[profiles.<name>]` in `factory.toml`. Operators manage them with `runweld profile list|add|use` or select one with `task start --profile <name>`. Each executor has an opaque provider and model and optional effort. Changing a role's provider without specifying a model clears the inherited model and fails validation until a model is supplied.
`[executors.reporter]` follows the usual factory, project and task precedence. Dispatch and retry use the task's resolved settings, respecting a frozen configuration.
Why: Keep existing profiles, historical runs and explicit role settings predictable while allowing a task to opt into two models.
Done: Define two profiles, select one at project scope and override the reviewer. Verify `runweld task executors <id>` resolves `[executors.default]` and all nine roles with no model leakage across providers, and confirm legacy `primary`/`secondary` keys are rejected on validation.
Done: Override reporter at factory, project and task scope in turn. Verify each takes precedence, then freeze the task and change the factory. The report and its retry use the frozen task override.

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

An operator can start a task with a pair of model IDs via `--primary` and `--secondary`. Both share the selected provider and optional effort. Primary covers Planner, Judge and Reviewer Full. Secondary covers Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta. The nine roles retain their identities.
The pair supplies a complete task base in place of factory role defaults or a preset. Explicit project role settings apply next and task role settings win last. A single explicit Reviewer assignment applies to both ranges. A draft reset removes just that role's exception and restores inheritance from the task's current tiers. Approval binds both tiers and all exceptions. Switching profiles or resetting a role cannot change an approved run.
Why: A common split should take two model names. Rare exceptions must remain visible and reversible even when their values match a tier.
Done: Start with two models and no exceptions -> the three Primary assignments and seven Secondary assignments resolve across nine roles. A lone tier or a conflicting explicit profile fails before workspace creation.
Done: Set Reviewer to the Secondary model, edit both tier models and reset Reviewer once -> Full inherits the new Primary and Delta the new Secondary. A separate Implementer override survives.
Done: Change only a tier or remove an equal-valued override before approval -> the old revision is stale. After approval, change shared settings and try a task profile switch or reset -> approved assignments and revision remain intact.

## tier-preview

Before dispatch, `task executors`, `plan review` and the read-only dashboard show all nine roles for a tiered task. Reviewer has Full and Delta lines. Each line shows role and mode where applicable, original tier in brackets, effective model, optional effort in parentheses and an explicit `· override` marker only for an exception. Provider and exact model IDs remain inspectable. Plan review describes the candidate. Effective views follow the approved snapshot after approval and distinguish drift. Worker history reflects actual dispatch.
Why: Operators need to know what will run, including which settings will follow future tier edits.
Done: Override Reviewer with the Full model -> both lines show that model and the marker, with Primary on Full and Secondary on Delta. Reset -> both markers disappear. Omitted effort has no empty brackets.
Done: Edit a tier after approval -> the candidate preview changes, effective assignments and recorded attempts stay unchanged.
