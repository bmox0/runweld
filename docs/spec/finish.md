# Finish

About: Integrating an accepted task branch into the target branch and cleaning up task resources.

## merge-needs-acceptance

`runweld finish apply`, `runweld finish link`, and `runweld finish confirm` independently verify that the task matches the configured finish mode (`link` and `confirm` are restricted to `merge-request`), has current judge approval, current land verification, an unmodified on-disk `<task>/guide.md` matching the published human-gate page, and explicit human acceptance matching the current branch HEAD and acceptance page revision before merging or recording completion.
Why: A status label or mismatched finish command cannot authorize integrating an unreviewed, unmerged, or modified branch.
Done: Attempt `finish apply`, `finish link`, or `finish confirm` on an `ff-only` task after adding a post-acceptance commit (and on a `merge-request` task after adding a commit or editing `guide.md`) and verify every finish command refuses (`wrong-finish-mode`, `acceptance-stale`, or `page-stale`) without modifying the target branch or marking the task `merged`.

## local-integration

When `[finish].how` is `ff-only` or `no-ff`, `runweld finish apply` verifies the task worktree is clean and at the accepted commit, integrates the branch locally into `[finish].target` without pushing to any remote, and sets task status to `merged`. If the target branch diverged (`ff-only`) or conflicts (`no-ff`), the merge is aborted cleanly, the task stays in `finish`, and conflicting paths are reported.
Why: Local merges never push unexpectedly and never leave the repository in a half-merged state.
Done: Run `finish apply` for both `ff-only` and `no-ff` tasks; confirm `main` advances cleanly with nothing pushed, and verify a diverged `ff-only` or conflicting `no-ff` target aborts safely without advancing status.

## merge-request-flow

When `[finish].how` is `merge-request`, `runweld finish apply` does not push or call external forge CLIs automatically; it validates acceptance and prints push/PR instructions for the operator or agent. After the pull/merge request is opened, `runweld finish link <url>` records the URL while preserving the worktree, and `runweld finish confirm` records the merge and runs cleanup once the request is merged.
Why: Keeping remote pushes and forge-specific PR creation explicit works uniformly across GitHub, GitLab, Gitea, Bitbucket, and self-hosted remotes without hidden credentials or network calls.
Done: Complete a `merge-request` task through `finish apply`, `finish link <url>`, and `finish confirm`; verify `finish apply` does not push, `finish link` records the URL and keeps the worktree, and `finish confirm` marks the task `merged` and cleans up.

## safe-cleanup

After integration completes, cleanup removes the task worktree (in `worktree` mode), managed symlinks (such as factory `AGENTS.md`), disposable caches (such as `__pycache__`), any allocated data directory, backup branches when `[finish].delete_backups` is `true` (default `true`), and the merged task branch when `[finish].delete_branch` is `true` (default `true`). If the worktree contains unknown ignored files, cleanup preserves the worktree and reports them so the operator can inspect or remove them and rerun `runweld finish cleanup` without re-integrating. Task history and artifacts in `$RUNWELD_STATE_DIR/tasks/` survive cleanup.
Why: Cleanup should reclaim worktrees, backups, and branches according to approved settings without destroying untracked local files or task evidence.
Done: Finish a task whose worktree contains a managed `AGENTS.md` symlink, `__pycache__`, and an unknown ignored file; verify the merge succeeds, cleanup preserves the worktree naming only the unknown ignored file, and rerunning `runweld finish cleanup` after removing that file completes cleanup and deletes the task branch and backups per `[finish]` settings.

## verified-completion

Successful integration follows the required execution and acceptance stages. Cancelling preserves the actual outcome. Recurring task exceptions may inform future settings only with an owner decision.
Why: Closing a task must not manufacture a successful run or change project defaults.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.
Done: Repeat the same explicit override → retro can suggest a project change without editing defaults. Switching presets alone creates no recommendation.
