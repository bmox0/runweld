# Land

About: Rewriting a judged task branch into clean, reviewable commits before the human gate.

## backup-first

Both `runweld judge land backup` and `runweld judge land revert` refuse a dirty worktree (naming the modified or untracked paths) unless `revert --force` is explicitly requested by the operator. Before any commit rewriting begins, `judge land backup` creates `backup/<branch>-<n>` at the judged HEAD and records its Git tree hash (`HEAD^{tree}`).
Why: Uncommitted files belong to whoever wrote them and must never be silently destroyed; the backup branch preserves every commit referenced by build and review evidence.
Done: Run `runweld judge land backup` with an uncommitted file and confirm it is refused without creating a backup branch.
Done: After landing commits, leave an uncommitted file in the worktree and run `runweld judge land revert` — verify it refuses and preserves both the branch and the file, while `runweld judge land revert --force` restores the backup explicitly.
Done: During autonomous `runweld run`, if `judge land verify` fails while uncommitted files exist in the worktree, verify the engine does not execute a destructive reset.

## checked-tree

Landing requires a recorded lander result bound to the judged backup and resulting commit. The lander prepares reviewable history, normally one commit, and accounts for any deliberate split or retained history. Verification checks the resulting tree against the backup. A mismatch requires a revert or an explicit, recorded `accept-diff` explanation before Human Gate. Both paths to Human Gate require the landing record.
Why: Equal trees establish content identity but cannot show whether anyone reviewed the history.
Done: Back up a branch with 14 working commits and go straight to verification. Neither verification nor a tree exception can skip the lander.
Done: Record landing for a clean single commit without rewriting it. Verify the same tree and open Human Gate. A subsequent unrecorded commit invalidates the landing record.
Done: Change the tree during landing. Verification reports the difference and an explicitly accepted exception remains visible in the guide.

## recorded

After landing, the task snapshot records the landed commit, verified tree and backup branch in `judge.land.verified`. The Human Gate page binds the commit and tree. Inspect the tree in Judge and the landed commit in Finish.
Why: Reviewers and auditors need traceability from the clean landed commits back to the backup commits referenced by phase reports and review findings.
Done: After `judge land verify`, find the task in `/api/state` and compare `judge.land.verified` fields `head`, `actual_tree_id` and `backup_branch` with Git.
