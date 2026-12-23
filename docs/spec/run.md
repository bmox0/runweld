# The Run File

About: Configuration hierarchy (`factory.toml`, `project.toml`, `<task>/run.toml`), executor profiles, isolation, and mandatory checks.

## config-hierarchy

Every new task initializes `<task>/run.toml` by merging `factory.toml` defaults (including the selected executor profile), `projects/<slug>/project.toml` overrides, and any `task start` CLI overrides, recording the Runweld CLI release that started the task. Existing tasks keep their frozen snapshot after `plan approve` even when shared factory or project configuration later changes.
Why: Shared defaults evolve smoothly for new tasks while in-flight and historical tasks stay reproducible under the exact terms approved for them.
Done: Start task A, approve its plan, change checks and executors in `project.toml`, and start task B -> task B inherits the new configuration while task A retains its frozen `run.toml`.

## onboarding-preview

Choose a registered factory before onboarding. `runweld project onboard --factory <name> --check --json` reports discovered checks and pending setup (including missing executor settings) without registering the project. Applying onboarding creates the project configuration under `<factory>/projects/<slug>/` and registers the checkout without modifying the target repository.
Why: Operators need to confirm what commands and models Runweld will execute before linking a repository.
Done: Run `runweld project onboard --factory <name> --check --json` in an unlinked repo -> the project remains unregistered; then run `runweld project onboard --factory <name>` -> project registers with zero changes inside the target checkout.

## executor-profiles-and-roles

Only factories define named presets. Every selected configuration uses a complete Primary and Secondary pair with independent providers, models, and optional effort. Reject incomplete or obsolete formats; changing a provider requires a matching explicit model. Reporter dispatch and retries follow the task's resolved assignments.
Why: One validated representation keeps previews and dispatch consistent across all roles.
Done: Choose a mixed preset -> independent providers and effort survive reload; replace Secondary -> all inherited roles update together; invalid or obsolete executor shapes fail validation before dispatch without silent conversion or fallback.

## approval-freezes-run

`<task>/run.toml` remains editable through `clarify`, `prototype`, and `plan`, and is validated by `runweld task config check` and `runweld plan review`. Approving the plan (`runweld plan approve --revision <rev>` or `runweld approve --revision <rev>`) atomically approves `<task>/spec.md`, preserves an immutable snapshot of the approved revision, and freezes `run.toml` into task state; modifying `run.toml`, `plan.md`, `summary.md`, or `spec.md` afterward invalidates the revision until explicitly reviewed and reapproved.
Why: Human approval binds both what is being built and how it will be executed, verified, and merged, while immutable snapshots preserve history for retrospectives.
Done: Edit `<task>/run.toml` before `plan approve` -> `plan review` updates the revision hash; changing a finish target or check command invalidates an earlier revision; approved revision snapshots survive later edits and `runweld prune`.

## workspace-isolation

By default (`[runtime].workspace = "worktree"`), `runweld task start` creates a dedicated task branch (`runweld/<id>`) and external worktree under `$RUNWELD_STATE_DIR/trees/<factory>/<slug>/<id>`. Setting `--workspace branch` (or `[runtime].workspace = "branch"`) runs directly on the task branch inside the checkout. When `[runtime].env_files` lists repository-relative files (rejecting path traversal), Runweld copies them from the source checkout into the new worktree.
Why: Dedicated external worktrees let multiple tasks run concurrently without colliding or leaving untracked files in the main checkout, while branch mode supports single-tree setups.
Done: Start two concurrent worktree tasks in one repository with `.env` in `env_files` -> each gets its own branch, worktree, and copied `.env`, while `../secret.env` is rejected.

## port-and-data-dir

When `[runtime].port = true` or `[runtime].data_dir = true`, `runweld task setup` (and `build start`) allocates a free local TCP port (`RUNWELD_PORT`) and/or isolated data directory (`RUNWELD_DATA_DIR`) per task and passes them, along with task workspace/path variables and machine-local environment entries, into `[runtime].setup`.
Why: Parallel tasks of the same project need independent runtime ports and data stores so their dev servers and tests do not collide.
Done: Start two tasks with `port = true` and `data_dir = true` while a port is occupied -> each task receives a distinct free port and isolated data directory, and `task setup --preview` displays them without executing setup.

## local-secrets

Machine-local test accounts and environment variables live in `$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml` with file mode `0600`, initialized by `runweld project secrets --init` and never committed to factory or target repositories. Keychain or external pointer values written in config are passed through literally and never resolved into task state or briefs.
Why: Credentials stay local to the operator's machine and never leak into Git repos or saved task artifacts.
Done: Initialize local secrets with `runweld project secrets --init` -> file mode is `0600`, and briefs preserve external pointer strings literally without expanding secrets into stored files.

## mandatory-checks

At task creation, pin the project's required check commands independently of editable task settings. Tasks may add extra checks, but a draft missing any pinned requirement cannot be approved. Review executes the deduplicated union of full and required checks (including required-only commands) on the current `HEAD`; missing or failing required checks cannot be waived.
Why: Task-specific edits must never silently drop mandatory project obligations.
Done: Remove a mandatory project check from a task draft -> approval is refused; run Review with a required-only check -> the deduplicated union runs on `HEAD` and a failing required check blocks completion.

## e2e-within-run-config

Automated verification scenarios declare their required services, devices, test data, and permitted substitutions, using approved task instructions and local secrets without exposing credentials in evidence. Unavailable requirements are recorded as `not-reached` with their reason and block a passing verdict until obligatory interactions are verified.
Why: A missing device, skipped dependency, or broken interaction must remain clearly distinguishable from a passed scenario.
Done: Break an obligatory interaction or make a required device unavailable -> failure or `not-reached` is recorded with evidence and no secret values leak, blocking a passing verdict until verified.

## task-model-tiers

Presets and one-off pairs assign Planner, Judge, and Reviewer Full to Primary, and Scout, Prototyper, Implementer, Verifier, Lander, Reporter, and Reviewer Delta to Secondary. Task exceptions override project exceptions, one Reviewer exception covers both review ranges, resetting a draft exception restores inheritance, and approval binds both tiers and every exception.
Why: Updating a tier updates every inheriting role consistently while preserving deliberate role overrides.
Done: Select a preset -> Planner, Judge, and Reviewer Full inherit Primary while the remaining roles inherit Secondary, matching the preview on first dispatch; replace Secondary -> inheriting roles update together; reset a draft exception -> inheritance is restored.

## tier-preview

Before dispatch, `runweld task executors`, `runweld plan review`, and the dashboard show all nine roles for a tiered task, with separate Full and Delta lines for Reviewer. Each entry shows the role (and review mode where applicable), inherited tier, effective provider/model and optional effort, and an explicit override indicator only when overridden. Plan review reflects the candidate draft; after approval, effective views follow the approved snapshot and highlight any drift, while worker history reflects what actually ran.
Why: Operators need to verify which models will run and which roles will follow future tier changes before dispatch.
Done: Override Reviewer with the Full model -> both Full and Delta lines display that model and the override indicator while preserving their original tier labels; reset -> both override indicators clear; edit a tier after approval -> candidate preview changes while effective assignments and recorded attempts stay pinned.

## executor-selection

Before dispatch, resolve task selection, project selection, or an unambiguous match for the calling chat provider. Surface unresolved choices without launching any agent. Retain resolved assignments until explicitly changed, and display differences before running with modified settings.
Why: Preparation must use the intended models reliably across restarts without silently picking an arbitrary provider.
Done: Offer one matching preset for the calling provider -> selected unambiguously; offer two matching presets or none -> ask once without launching agents across preparation, messages, imports, or recovery; change an executor in the draft -> display the diff and wait before dispatching with the new assignment.

## capabilities-and-requirements

Project capabilities describe available commands and operating instructions; task requirements select only what this change needs; mandatory project checks survive every override.
Why: A repository may support more platforms or services than a single change touches.
Done: Onboard and inspect a project -> capabilities, defaults, resolved commands, and unknowns are visible without running checks or editing files; prepare a task needing only selected services -> unrelated dependencies stay optional while invalid dependencies block approval.

## host-slots

Configure local agent and check concurrency limits live via CLI or host TOML (defaults: two agents and one check).
Why: All factories sharing one execution daemon share the same machine's CPU and memory.
Done: Start five tasks across two projects -> at most two agents and one check run concurrently by default; update limits via CLI and TOML -> increases admit queued work, decreases drain naturally, and invalid values leave existing configuration intact.
