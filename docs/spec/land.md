# Land

About: Rewriting a judged task branch into clean, reviewable commits before the human gate.

## backup-first

Both `runweld judge land backup` and `runweld judge land revert` refuse a dirty worktree (naming the modified or untracked paths) unless `revert --force` is explicitly requested by the operator. Before any commit rewriting begins, `judge land backup` creates `backup/<branch>-<n>` at the judged `HEAD` and records its Git tree hash.
Why: Uncommitted files belong to whoever wrote them and must never be silently destroyed; the backup branch preserves every commit referenced by build and review evidence.
Done: Run `runweld judge land backup` with an uncommitted file -> refused without creating a backup branch.
Done: After landing commits, leave an uncommitted file and run `runweld judge land revert` -> refused, preserving both branch and file; `runweld judge land revert --force` restores the backup explicitly.
Done: Fail `judge land verify` during autonomous `runweld run` while uncommitted files exist -> the engine does not run a destructive reset.

## checked-tree

Landing requires a recorded lander result bound to the judged backup and resulting commit. The lander prepares reviewable history (normally one commit) and accounts for any deliberate split or retained history. Verification checks the resulting tree against the backup; a tree mismatch requires either reverting or recording an explicit `accept-diff` explanation before Human Gate. Both paths to Human Gate require the landing record.
Why: Identical tree content alone cannot prove that commit history was reviewed, and unapproved tree changes during rewrite must be caught before acceptance.
Done: Back up a multi-commit branch and go straight to verification -> neither verification nor a tree exception can skip the lander.
Done: Record landing for a clean single commit without rewriting it -> verification succeeds and opens Human Gate; adding an unrecorded commit afterward invalidates the landing record.
Done: Alter the tree during landing -> verification reports the difference, and an explicitly accepted exception stays visible in the review guide.

## recorded

After landing, the task state and Human Gate page bind the landed commit, verified tree, and backup branch so reviewers can inspect the tree during Judge and the landed commit during Finish.
Why: Reviewers and auditors need traceability from the clean landed commits back to the backup commits referenced by phase reports and review findings.
Done: Complete `judge land verify` -> the task snapshot and Human Gate record match Git's landed commit, tree hash, and backup branch.
