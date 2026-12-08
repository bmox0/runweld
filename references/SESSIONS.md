# Executors and build handoff

`AGENTS.md` supplies shared rules and prescribed checks.

## Select executors

`CLI` is `runweld`. `CLI executor show` reads the checkout's confirmed roles.
Add `PLAN` for the recorded or approved roles. Each binds its own provider,
model and optional effort.

Planning, coordination, first review (including small gates) and judges use
primary. Helpers, prototypes, implementation, fixes, verify/E2E, rechecks and
round reviews use secondary. Explicitly dispatch the selected model/effort;
absent effort uses the provider default. Surface unsupported settings before
dispatch; never inherit, substitute or translate a preset.

## Bind workers

Use the brief command from `CLI next --plan <plan>`.
Follow `adapters/<host>/workers.md` when present.
Run the brief’s pinned instruction command for the role (for example
`runweld reviewer --plan PLAN` on the selected release).
Check higher-priority host instructions. Coordinators never implement or reuse
implementers as independent reviewers or judges.

Give each clean context its authoritative role source, absolute brief/protocol
paths, assignment/territory or range, approved executor, cwd, return channel and
report commands. Initialization evidence records loaded sources, settings
requested/effective, cwd/branch and boundaries. Report conflicts before acting.
Workers never dispatch. Independent ready phases may run concurrently.

Use native messages and continuation when available. Otherwise return actionable
questions, errors or results via the host's result channel or agreed
report artifact. The coordinator collects them and answers within existing
authority. Questions leave work pending. Workers retain report commands.
Record transitions without duplicate reports.

## Start and recover once

Present the `CLI plan review` summary in chat with summary, plan and run links,
available prototypes, screenshots, bug cause and evidence. Explain changes on
reapproval. Record one decision per revision.
Approving the plan immediately opens `build` in the same session or in the
Runweld engine. Optional separate-session resume coordinates remain available
via `CLI task handoff <id>` (`native`, `manual`, or `local`).
Record plan/run/build-skill paths, tree, session IDs, contact/channel and
the human's language beside the plan. Approval records acceptance authority.
Tracked documents and examples follow comparable project documents' language.
The coordinator or engine owns phase/build/gate transitions; workers retain prescribed
reporting, verdict and land commands. A controller only relays unless granted
acceptance authority; it cannot approve its own result.

Resume with `CLI next` or `CLI next <id>`. Add `--details` for paths
and reports or `--json` for exact actions. Check the writer, reports and Git
before resending. Timeout, idle, delivery and prompts imply no approval or completion.
Retain role, brief, assignment, executor, tree, contact, reporting and pending
questions/answers. Resume without repeating `phase start` or completed work.

When continuation is unavailable, replace only after the old attempt and all
write-capable jobs are confirmed stopped. An unreachable or unknown attempt
blocks replacement; CLI locks do not stop delayed reports/commits. Report an
exit before restart. Give the same role an updated brief with verified progress,
existing reports and pending answers, then resume the existing assignment.

## Questions and acceptance

Answer routine questions from existing authorization and surface other questions
and permission prompts to the contact. At the human gate relay the validated
guide verbatim and link the page. Recover it with `CLI page <plan> --show`.
Wait while the contact opens the result. Relay notes, rounds and approval
unchanged to the same inspected writer. Retain incoming words while it works.
Notes alone start no round. Only the named approver or designated acceptor accepts: `CLI accept <plan> --by <name>
--words "<unchanged approval>"` binds current judge/land/page. Finish as configured
when instructed, reusing authorization. Run finish and read its final result
from the surviving project checkout. Watch through rounds and any pending cleanup.
