# Vocabulary

## Factory and storage

- **Factory.** A portable Git-friendly directory (`<factories_root>/<name>/`) storing `factory.toml`, `shared/lessons.md`, and per-project folders `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`.
- **Machine-local runtime.** `$RUNWELD_STATE_DIR` (default `~/.local/state/runweld/`): SQLite WAL database (`runweld.db`), isolated worktrees (`trees/`), task artifacts (`tasks/`), `0600` local test secrets (`local/`), and separate execution and UI daemon files. Never committed to product repos.
- **Project.** A local Git repository linked to a factory via `runweld project onboard` or `runweld project link` with zero Runweld files written inside the repository.

## Task and configuration

- **Task.** One tracked unit of work with an ID, branch (`runweld/<id>`), external worktree (or `--workspace branch`), SQLite state, and task folder under `$RUNWELD_STATE_DIR/tasks/<factory>/<slug>/<date>-<id>/`.
- **Run file.** `<task>/run.toml`, initialized from factory and project settings on `runweld task start`. Holds executors, phase and Review checks, selected requirements, verification scenarios, runtime, and finish mode. Editable until `runweld plan approve` freezes it into task state.
- **Executor profile.** A named Primary and Secondary pair defined in `factory.toml` and managed via `runweld profile list|add|use`. A project or task can select the preset.
- **Runner.** A pluggable CLI adapter (`agy`, `codex`, `opencode`) invoked by the Runweld engine to run agent turns.

## Supervised execution

- **Run.** One period of authorized autonomous work, which can span many attempts and end at a decision, stop, blocker or completion.
- **Execution daemon.** One coordinator per state directory. It reconciles authorized runs independently of the dashboard and the submitting client.
- **Attempt.** One agent invocation or check. Each agent attempt has its own worker terminal in local herdr-core (`hc`).
- **Application.** Recording a validated result's effect on the task. A worker can finish before the Engine applies its result.
- **Session.** Provider conversation scoped to preparation (`planner`), a phase, or sequential fixes and rounds in a task. `scout`, `prototyper`, `reviewer`, `verifier`, `judge`, `lander`, and `reporter` start fresh.

## Stages (8, strictly ordered)

1. **Clarify** (`clarify` / `clarify bug`). Feature interview to settle scope and open questions, or bug reproduction on the base commit with a failing test patch.
2. **Prototype** (`prototype`). Optional throwaway HTML, in-app, or logic prototype to settle a design question before planning.
3. **Plan** (`plan`). Unified drafting (or Planner-reviewed `plan import`) of optional `<task>/spec.md` (`+`, `~`, `-` product rule deltas or absent/`none`) plus `<task>/plan.md` and `<task>/summary.md`. Iron Gate #1 approval requires explicit `--revision`, binds live spec digest, plan, summary, and `run.toml`, atomically approves `spec.md`, saves `<task>/revisions/<rev>/`, freezes `run.toml`, and opens `build`.
4. **Build** (`build`). Parallel implementation of ready phases inside assigned territories, plus feedback rounds when ordered.
5. **Review** (`review`). Applies approved `spec.md` to `docs/spec/`, runs full and required project checks, fresh independent code review, bounded fix loop, and E2E verification of all automated Done cases.
6. **Judge** (`judge`). Fresh judge (with tracked-file and `HEAD` immutability verified by the Engine) mapping diff changes to real plan/spec references and issuing `pass`, `round`, `question`, or `evidence-owed`, followed on `pass` by hybrid **Land**: `judge land backup`, `lander` commit shaping, `judge land record`, and `judge land verify` (`HEAD^{tree} == backup^{tree}`). A tree difference requires a revert or an explicit `judge land accept-diff` explanation against the recorded landing.
7. **Human gate** (`human-gate`). Human reviews `<task>/guide.md`, E2E captures, diffs, and decisions, then accepts (`runweld human-gate accept`) or adds notes for a feedback round.
8. **Finish** (`finish`). Local merge (`ff-only` / `no-ff`) via `runweld finish apply`, or PR/MR via `runweld finish link` + `runweld finish confirm`, followed by worktree/branch cleanup and `<task>/report.md`.

## Artifacts and records

- **Handoff.** `<task>/handoff.md`, generated automatically on `runweld approve` or manually via `runweld handoff`, resetting planner session context cleanly between stages.
- **Finding.** A review item classified as `defect`, `convention`, `observation`, or `unjudged`.
- **Note.** Human or judge feedback with a cause (`bug`, `off-plan`, `proto-mismatch`, `clarify-miss`, `proto-miss`, `feel-ui`, `code-taste`, `task`) addressed in a feedback round.
- **Report.** `<task>/report.md`, durable summary written on task completion/merge before ephemeral `briefs/` and `logs/` age out via retention pruning.
