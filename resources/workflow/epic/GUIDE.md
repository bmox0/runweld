---
name: epic
description: Keep work that needs more than one plan — the shared decisions and the ordered list of plans. Only when the human asks for an epic.
---

# Epic

An epic exists only on the human's word; by default the work is one plan. It
holds what the plans share and the order they go in.

Write `<topic>.md` under `docs/epics/` (or your factory's project directory):

```markdown
# Epic: <topic>

## Goal
<what the whole body of work makes possible, in the human's terms>

## Decisions
- <decision> — <the reason>

## Out of scope
- <what a reader would assume is included and is not>

## Interfaces
<shapes passed between plans, written once>

## Plans
| # | Plan | Territory | Waits for | Status |
|---|---|---|---|---|
| 1 | Transport and tool registration | `server/transport/` | — | merged |
| 2 | First tool over the service layer | `server/tools/` | 1 | building |
| 3 | Call log and access revocation | `server/log/`, `server/auth/` | 1 | |
```

The decisions bind every plan, and no plan reopens one. A decision that turns
up while planning one plan and binds another moves here; it is never copied.

Each row is a finished feature, not a step. Rows with overlapping territories
wait for each other. Each row starts as a task (`runweld task start <id>`) with
`Epic:` pointing here, once its dependencies merge. A row's Status stays empty
until started. Rows merge or split as planning shows what fits.

End with the list in front of the human; the first row that waits for nothing is
next.
