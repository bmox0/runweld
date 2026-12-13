# Land

About: Rewriting a judged task branch into clean, reviewable commits before the human gate.

## backup-first

Both `runweld judge land backup` and `runweld judge land revert` refuse a dirty worktree (naming the modified or untracked paths) unless `revert --force` is explicitly requested by the operator. Before any commit rewriting begins, `judge land backup` creates `backup/<branch>-<n>` at the judged HEAD and records its Git tree hash (`HEAD^{tree}`).
Why: Uncommitted files belong to whoever wrote them and must never be silently destroyed; the backup branch preserves every commit referenced by build and review evidence.
Done: Run `runweld judge land backup` with an uncommitted file and confirm it is refused without creating a backup branch.
Done: After landing commits, leave an uncommitted file in the worktree and run `runweld judge land revert` — verify it refuses and preserves both the branch and the file, while `runweld judge land revert --force` restores the backup explicitly.
Done: During autonomous `runweld run`, if `judge land verify` fails while uncommitted files exist in the worktree, verify the engine does not execute a destructive reset.

## checked-tree

`runweld judge land verify` compares `HEAD^{tree}` against the recorded backup tree hash (`backup/<branch>-<n>^{tree}`). If the trees match, it opens `human-gate`. If a commit hook or edit altered the tree, verification fails and prints the diff; the operator or coordinator must either revert to backup or explicitly accept the difference with `runweld judge land accept-diff --note "<reason>"`, which remains visible on the human-gate page.
Why: Review checks and the judge vouched for one exact source tree; any post-judgment tree change must be reverted or explicitly explained to the human reviewer.
Done: Rewrite a judged branch into clean commits with identical file contents and verify `judge land verify` passes and opens `human-gate`.
Done: Modify a file after `judge land backup`, confirm `judge land verify` refuses with the tree difference, and verify `judge land accept-diff --note "..."` records the exception visibly for `human-gate`.

## recorded

After landing, task status, Runweld UI, and the human-gate acceptance record display the landed commit SHA, the checked tree hash, and the `backup/<branch>-<n>` reference holding the pre-land commits.
Why: Reviewers and auditors need traceability from the clean landed commits back to the backup commits referenced by phase reports and review findings.
Done: Inspect `runweld task status --json` and `/api/state` after `judge land verify` and confirm `land.head`, `land.tree`, and `land.backup` are all recorded accurately.
