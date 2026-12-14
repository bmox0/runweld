# Build

About: Autonomous and guided execution of an approved plan through phases, review, judge, rounds, and human gate.

## state-through-commands

Every stage transition (`clarify` → `prototype` → `spec` → `plan` → `build` → `review` → `judge` → `human-gate` → `finish`) is enforced by the CLI state machine in SQLite. Commands validate required files, approvals, commit ranges, check records, verdicts, and revision hashes before advancing state and refuse shortcuts or stale prerequisites without mutating state.
Why: Deterministic engine rules guarantee no prompt drift or status shortcut can skip human approval, code review, mandatory checks, or landing verification.
Done: Attempt out-of-order transitions (`review start` before phases done without `--note`, `judge verdict pass` with missing checks or unreviewed range, `finish apply` before `human-gate accept`) and verify each is refused cleanly with a recovery hint.

## parallel-phase-execution

The planner assigns each phase explicit file `Territory:` paths and `Waits:` dependencies; overlapping territories between independent phases are rejected at `plan compile`. Ready phases whose dependencies are closed can run in parallel (up to `--max-parallel`, default 3) inside the task worktree, each driven by a fresh `implementer` worker using TDD.
Why: Explicit file ownership and dependency graphs unlock safe parallel implementation without merge conflicts inside the task branch.
Done: Compile a plan with two independent non-overlapping phases and one dependent phase; verify overlapping independent territories are refused, independent phases become ready together, and the dependent phase unlocks only after both close.

## phase-done-checked

Before `runweld build phase done <N>` closes a phase, the CLI verifies against Git that every reported commit lies on the task branch after `base`, touches only paths in the phase's `Territory:` or explicit `build grant` entries, leaves all owned paths clean (nothing unstaged or staged), and reports an outcome for every configured `[checks].phase` command.
Why: Verifying phase reports against Git prevents silent scope creep, uncommitted leftovers, or skipped checks from unlocking downstream phases.
Done: Commit one file inside a phase's territory and one outside, leave a file staged, and run `build phase done`; verify it fails naming both violations, and closes cleanly once the outside path is granted, the staged file committed, and the report updated.

## autonomous-ioc-engine

After Prototype approval or skip, or after confirmed bug reproduction, the Engine can draft the spec and plan with a human checkpoint after each. Once the plan is approved, `runweld run [TASK_ID]` drives Build through landing. The Engine selects ready work, invokes the configured role executors, validates structured results and advances through CLI commands. It pauses for blockers, human decisions and Human Gate.
Why: Control flow belongs in deterministic code rather than fragile prompt instructions, and every runner obeys identical transition guards.
Done: Start a reviewed plan with `runweld approve <id> --revision <rev> --detach`. Verify the first phase starts, independent phases run in parallel, and a passing run publishes a guide and pauses at `human-gate`. Repeat with `runweld run` on an already approved plan.

## live-process-recovery

The Engine uses a SQLite `task_leases` lock to prevent concurrent runs in one worktree. It tracks worker PIDs and process groups and checks live process identity before recovery or termination. `runweld stop` targets the selected task. Starting or stopping `runweld ui` leaves workers and leases alone.
Why: Restarting the UI daemon or running `runweld run` from a second terminal must never spawn two concurrent writers in the same worktree.
Done: Hold an active task lease with a live child worker PID, initialize a new `TaskOrchestrator` and verify recovery keeps the live attempt `running` and refuses a second `run` against that worktree until the live worker exits or is explicitly stopped.

## level-from-diff

`runweld review start` applies the approved spec to `docs/spec/` and computes the cycle's gate level from the plan's `Gate:` setting, automatically promoting `small` to `normal` whenever the branch diff touches any path outside the plan's assigned territories or grants (excluding generated `docs/spec/` files). Nonmanual `Done` cases remain automatable so promoted cycles run E2E verification instead of treating every case as manual.
Why: A change that escapes its planned blast radius must receive full E2E verification rather than remaining on a small manual-only gate.
Done: Create a `Gate: small` plan with a nonmanual Done case, modify a file outside phase territory before `review start`, and verify the review cycle promotes to `normal` and dispatches the E2E verifier for that case.

## checks-and-review-first

Every review cycle runs the union of `[checks].full` and `[checks].required` bound to exact HEAD alongside independent code review (primary executor on the first review of a range; secondary on targeted rechecks). In autonomous `runweld run`, full checks and code review run and fix any defects before dispatching the E2E verifier on the clean revision, avoiding wasted E2E runs on broken code.
Why: Running fast checks and code review first catches defects immediately and keeps E2E verification focused on a green build.
Done: Drive a `normal` gate task through `review`; verify full and required checks plus primary code review complete before E2E verification runs on the clean commit, and verify changing HEAD invalidates prior check and review coverage.

## findings-and-bounded-fixes

Reviewers record structured findings (`defect`, `convention`, `observation`, `unjudged`) and explicit range completion through `runweld review finding` and `runweld review complete`; verifiers record Done case outcomes (`passed`, `failed`, `not-reached`) through `runweld review verify result` with verified capture paths. Open defects, convention violations, failed checks, and failed Done cases enter a single bounded fix list (`runweld review fix`); an item that survives its fix moves to Open for judge or human decision instead of looping indefinitely. Fix caps and round convergence limits are enforced solely in code and never stated as quotas in agent prose.
Why: Structured records eliminate free-text parsing ambiguity and prevent infinite fix or round loops.
Done: Record findings across all valid kinds (confirming invalid kinds are rejected), run a fix cycle where one defect recurs with `--again`, verify the surviving defect moves to Open, and verify `scripts/test test/cli/harness.test.sh` confirms no numeric fix/round quotas appear in agent prose.

## fresh-primary-judge

Every judge verdict runs in a fresh, read-only `primary` executor context reading the plan, review findings, check records, E2E outcomes, and recorded decisions. The judge issues one of four verdicts: `pass` (opens `land`), `round` (opens a feedback round with judge notes in the judge's exact words, up to `[pipeline].max_auto_rounds`), `question` (pauses for explicit human input via `runweld judge answer`), or `evidence-owed` (requests missing reviewer or verifier evidence). After a human answers a `question` or owed evidence arrives, autonomous `runweld run` always invokes a fresh judge verdict on the updated evidence instead of reusing the prior verdict. At the configured auto-round limit the Engine waits for human direction. `runweld run <id> --grant-round` grants one additional round. A separate guard against consecutive Judge rounds can record a stopped verdict and escalate to landing and human review.
Why: Independent judgment catches gaps implementers miss, and human answers or newly gathered evidence must actually be re-evaluated by the judge.
Done: Drive an autonomous task where the judge returns `evidence-owed`, then `question`, then receives `runweld judge answer --text ...`; verify the engine gathers the owed evidence, pauses for the answer, re-invokes the judge after the answer, and proceeds to `land` and `human-gate` once the judge returns `pass`.

## judge-after-every-round

Whether initiated by the judge (within `[pipeline].max_auto_rounds`) or by the human at `human-gate` via feedback notes (`runweld human-gate note add`), every feedback round implements the recorded notes in their author's words, opens a fresh review cycle, and ends with a fresh primary judge verdict before landing and publishing an updated human-gate page.
Why: Post-review changes can introduce regressions and must be re-verified and re-judged before acceptance.
Done: Add a human note at `human-gate`, run `build round start|report|done`, complete the fresh review cycle and judge `pass`, and verify landing and a new human-gate page supersede the earlier acceptance.

## human-check-guide

At `human-gate`, a validated review guide (`<task>/guide.md`) is published via `runweld human-gate page write` with the exact worktree/URL, manual Done cases to try, coordinator decisions recorded mid-build, any land-diff exception notes, and open items to accept or defer. Acceptance (`runweld human-gate accept` or `runweld approve`) binds to both the landed commit SHA and the published acceptance page revision hash (`--page-revision` for `human-gate accept` or `--revision` for `approve`).
Why: The human reviewer must know exactly what to verify and what trade-offs they are accepting, and acceptance must apply strictly to the version they actually read.
Done: Publish a human-gate page, verify `human-gate accept` succeeds with the current `--page-revision` and refuses if the page is rewritten or a new commit is added after the human loaded the page.

## context-handoffs-and-reports

At discovery and spec checkpoint approvals (`clarify`, `prototype`, `spec` via `runweld approve`) or on demand (`runweld handoff`), Runweld generates `<task>/handoff.md` capturing settled decisions and artifacts and resets the planner session ID so the next stage begins with clean context; approving `plan` clears planner session state before entering `build`. When a task finishes or closes, Runweld generates `<task>/report.md` summarizing outcomes, attempts, token usage, and timing.
Why: Clean stage handoffs prevent context bloat across discovery and planning, and structured reports give teams an audit trail and retrospective data.
Done: Run `runweld approve` on discovery/spec stages and `runweld handoff`, confirm `<task>/handoff.md` is written and planner session ID resets; finish a task and confirm `<task>/report.md` is written.
