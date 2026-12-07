# Distribution

The CLI delivers the selected release’s workflow instructions.

### shared-resources — CLI installations expose the same workflow guides, roles, references and CLI from the intended revision

Why: instructions without their resources do not install the workflow

- Load complete packages from relocated paths → command instructions, role sources, references and CLI resolve to the intended revision; target-project profiles/artifacts stay outside package code.
- In a Qoder session, invoke the CLI and dispatch all three roles → capture loaded sources, role identity, requested/reported settings and result delivery; unavailable settings or authentication are not passed

### system-cli — Project and task entry guide an agent from chat onboarding through interruption and finish

Why: a fresh session needs the next authorized action in context

- In an empty Git checkout run `next --json` then the offered preview. Nothing is written. Inspect proposed commands, sources and both roles. Apply the confirmed settings and see a per-path outcome. Repeat and verify byte-identical project files.
- Commit shared setup and clone it. The clone has the root lock and no local configuration. With both global defaults supplied, a new agent still asks for confirmation. Save one role, stop, and finish from a fresh process. Removing only the managed block or ignore rule offers repair and preserves adjacent user text.
- Open a checkout with similarly titled tasks, select one by ID, and recover from its linked worktree. Read the next action before history. On an approved plan a separate start is still required. Inspect detailed output and execute a permitted JSON action in its declared cwd. For an unknown ID, follow the displayed recovery command.
- Starting with only the README chat prompt, complete onboarding and follow a disposable task through approval, verification, human acceptance and local finish. A fresh agent can identify outstanding checks, recorded decisions and the next owner after interruption.

### factory-knowledge — Factory repositories own project configuration, agent instructions, and lessons outside target repositories

Why: evolving the pipeline or running multiple projects must not pollute product repositories with lockfiles or workflow boilerplate

- Initialize a factory repo with `runweld factory init` and onboard a target repo with `runweld project onboard`. Verify zero files are created or modified inside the target repository (no `runweld.lock`, no `.runweld/`, no `.gitignore` edits).
- Clone the same factory repo on another machine and bind a checkout via `runweld project link` (auto-matching by `git remote`). Verify effective config merges `factory.toml` defaults with `projects/<slug>/project.toml`.

### zero-footprint-worktrees — Task worktrees, SQLite WAL state, and local secrets live under `$RUNWELD_STATE_DIR`

Why: parallel tasks across multiple projects need concurrent state storage without leaving untracked directories in product checkouts

- Start tasks in two linked projects across two factories. Verify worktrees live under `$RUNWELD_STATE_DIR/trees/<factory>/<slug>/<id>`, state persists in `$RUNWELD_STATE_DIR/runweld.db` (SQLite WAL), and factory `AGENTS.md` is invisibly symlinked via `.git/info/exclude` only when untracked in the repo.

### task-artifacts — Each new task keeps its plan and execution records in one dated task directory

Why: humans can browse runs and retain evidence after the working tree is removed

- Create two tasks. Choose explicitly in the main checkout and resume by worktree. Retry across a date boundary. Each task has one dated plan directory holding its artifacts through finish.

### task-outcome — The owner can complete or cancel a task at its current stage and inspect the preserved result

Why: a task can reach its goal before Git integration or stop on its owner's decision

- Complete a disposable 7.2.0 task at Plan with an accepted Prototype artifact. A fresh CLI shows completed at Plan, opens the saved prototype, and omits the task from suggested work. History and release pin survive.
- Cancel a task with a compiled plan and reopen its status. The cancelled outcome and actual stage survive; another closure cannot overwrite it, and a stale workflow command cannot advance it. The branch and evidence remain accessible.

### command-help — Root, group and command help let an agent discover an operation, carry it out and verify the result

Why: a fresh agent needs accurate examples, effects and next steps directly in the terminal

- Read root help outside a project, find a task action, and invoke both help spellings. The text agrees, explains authorization and effects, gives a usable example, and shows how to check the outcome. An unknown command path gives a helpful usage error.
- Open the bare plan guide, its command help, and help agents for a selected run. Each produces the intended instructions; the root examples and grouped command names correspond to the shipped CLI.

### published-install — Default installation and CLI updates select an exact published stable release

Why: two installs against the same release should use the same code

- With an unpublished branch tip, a prerelease and a published stable release, install into a clean prefix and update an existing one. Both select the stable revision. A failed lookup or damaged download preserves the working selection. A missing locked build in a clone identifies the exact build to install. Move a test project's root lock to another valid build and resume an already started task on its recorded build.
