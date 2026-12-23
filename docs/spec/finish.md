# Finish

About: Integrating an accepted task branch into the target branch and cleaning up task resources.

## merge-needs-acceptance

`runweld finish apply`, `runweld finish link`, and `runweld finish confirm` each independently verify that the command matches the configured finish mode (`link` and `confirm` apply only to `merge-request`), that judge approval and landing verification are current, that on-disk `<task>/guide.md` matches the published human-gate page, and that explicit human acceptance matches both the current branch `HEAD` and the published page revision before merging or recording completion.
Why: A status label or mismatched finish command must never integrate an unreviewed, unaccepted, or post-acceptance-modified branch.
Done: Attempt `finish apply`, `finish link`, or `finish confirm` with a mismatched finish mode, a post-acceptance commit, or an edited `guide.md` -> every finish command refuses without modifying the target branch or marking the task `merged`.

## local-integration

When `[finish].how` is `ff-only` or `no-ff`, `runweld finish apply` verifies the task worktree is clean and at the accepted commit, inspects target branch divergence read-only before attempting a local merge, integrates the branch locally into `[finish].target` without pushing to any remote, and marks the task `merged`. If the target branch moved ahead (`ff-only`) or conflicts (`no-ff` / `merge-request`), `finish apply` refuses before mutating the checkout, leaves the task active in `finish`, preserves acceptance binding to the verified revision, and reports the ahead commits and overlapping or conflicting paths. When `[finish].target` moved ahead cleanly without conflicts under `no-ff` or `merge-request`, `finish apply` proceeds and surfaces a non-blocking warning.
Why: Detecting stale or conflicting target branches before merging prevents half-merged checkouts, avoids silent integration of unverified conflict resolutions, and keeps non-conflicting merges moving.
Done: Run `finish apply` for both `ff-only` and `no-ff` tasks -> unchanged `main` merges cleanly with nothing pushed; a diverged `ff-only` or conflicting `no-ff`/`merge-request` target refuses before touching the checkout while preserving acceptance binding to the verified revision, and a non-conflicting `no-ff`/`merge-request` advance proceeds with a warning.

## merge-request-flow

When `[finish].how` is `merge-request`, `runweld finish apply` never pushes or calls external forge CLIs automatically; it validates acceptance and prints push/PR instructions. Once the pull/merge request is opened, `runweld finish link <url>` records the URL while preserving the worktree, and `runweld finish confirm` records the merge and runs cleanup after the request is merged.
Why: Keeping remote pushes and forge-specific PR creation explicit works uniformly across GitHub, GitLab, Gitea, Bitbucket, and self-hosted remotes without hidden credentials or network calls.
Done: Complete a `merge-request` task through `finish apply`, `finish link <url>`, and `finish confirm` -> `finish apply` does not push, `finish link` records the URL and keeps the worktree, and `finish confirm` marks the task `merged` and runs cleanup.

## safe-cleanup

After integration completes, cleanup removes the task worktree (in `worktree` mode), Runweld-managed symlinks, disposable build caches, any allocated data directory, backup branches when `[finish].delete_backups` is `true` (default), and the merged task branch when `[finish].delete_branch` is `true` (default). If unknown ignored files remain in the worktree, cleanup preserves the worktree and lists them so the operator can inspect or remove them and rerun `runweld finish cleanup` without re-integrating. Task history and artifacts in `$RUNWELD_STATE_DIR/tasks/` always survive cleanup.
Why: Cleanup should reclaim temporary resources according to approved settings without destroying untracked local files or task evidence.
Done: Finish a task whose worktree contains a managed `AGENTS.md` symlink, `__pycache__`, and an unknown ignored file -> merge succeeds, cleanup preserves the worktree naming only the unknown ignored file, and rerunning `runweld finish cleanup` after removing it completes cleanup and deletes branch and backups per `[finish]` settings.

## verified-completion

Successful integration requires completing the accepted execution, review, judge, and human-gate stages. Cancelling records the actual unshipped outcome instead of completion. Recurring task exceptions may prompt a retrospective recommendation to update project defaults, but never modify shared settings without an explicit owner decision.
Why: Closing a task must neither fabricate a successful delivery nor silently rewrite project defaults.
Done: Attempt to record completion before acceptance -> refused; cancel an active task -> preserves the unshipped outcome; repeat the same explicit task override -> retro may suggest a project default update without editing configuration, while switching presets alone creates no recommendation.

## retro-lessons

Every passing judge verdict records `retro: "yes" | "no"` (with a single-line `retro_reason` when `"yes"`), persisted in task state, `<task>/judge.md`, and `<task>/report.md`. After `finish apply` or `finish confirm`, Runweld recommends `runweld finish retro <id>` only when Judge set `retro: "yes"` or Human Gate recorded feedback notes or follow-up rounds; clean tasks (`retro: "no"` with no human-gate rework) stay silent and produce no retro files. `runweld finish retro <id>` inspects `<task>/report.md`, `notes.md`, `judge.md`, `plan.md`, review findings, and verify results, separates missed regressions from new feature wishes and consciously accepted exceptions, scrubs secrets and machine-local paths, and routes project-specific stack/file/E2E lessons to `<factory>/projects/<slug>/lessons.md` while reserving `<factory>/shared/lessons.md` for cross-project discipline. Default preview mode writes nothing; `--apply <all|indices>` appends only owner-selected lessons with deterministic deduplication.
Why: Institutional lessons should capture real missed regressions without nagging on clean tasks, turning wishes or accepted exceptions into bogus rules, leaking secrets/paths, or writing unapproved duplicates.
Done: Finish a clean `retro: "no"` task -> `finish apply` emits no retro prompt and `finish retro` creates no files; finish a task with `retro: "yes"` or human-gate regression notes, a `task` wish, and an accepted exception -> `finish apply` recommends retro, `finish retro` preview leaves files untouched while classifying, routing, and sanitizing candidates, and repeated `--apply` appends only approved lessons once without duplicates.
