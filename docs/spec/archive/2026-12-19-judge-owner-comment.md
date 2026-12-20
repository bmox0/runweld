# Owner comments on granted Judge rounds

## Why

When the Judge reaches the automatic limit, the owner may have an external review to pass to the implementer. The task must show which instructions came from the Judge and which came from the owner, even after a restart.

## Spec

~ build#round-limit-decision
At the automatic round limit, wait for explicit direction. Granting one more round authorizes exactly that Judge round. Only an explicit grant for the pending decision may carry an optional multiline owner comment. Keep the Judge notes in their existing format, order and authorship. In both autonomous and guided implementer briefs, follow the notes with a separate `Owner comment` section containing the exact supplied text when present. Without a comment, preserve the existing grant behavior and brief.
Round history retains the text, owner attribution and round number. Recovery of the same authorized request preserves the comment exactly once and cannot grant a later round. All question, round limit, consecutive Judge round and approval safeguards still apply.
An authorized pass on the checked revision records the disposition of outstanding items, clears the matching limit, ends that Judge streak and continues through landing. Superseded Judge notes remain visible in history without becoming open human feedback.
Why: Owners can pass on external feedback without changing who wrote the findings. Either decision preserves outstanding risks and avoids repeating a decision already made.
Done: Grant a capped round with two Judge notes and a multiline owner comment -> both briefs show the unchanged notes followed by one verbatim owner block. The numbered Judge round identifies the owner text separately.
Done: Recover the authorized request before or after round creation and regenerate the brief -> one grant opens one round with one copy of the comment. A later grant without a comment has the original brief format and the earlier text remains in history.
Done: Supply a comment without a grant or against a superseded decision -> no round opens and no comment attaches to a later decision.
Done: Choose manual review with two Judge items outstanding. The next action continues landing. Both items appear in the guide, unrelated human notes remain open and acceptance still requires the human's approval.
Done: Change the reviewed revision or leave a required check failing. An override cannot bypass the existing guards.
