# The spec format

What must stay true about a product, and why, lives in `docs/spec/`, written by `runweld spec apply` from an approved `<task>/spec.md`. This file defines the grammar and commands.

## An area file (`docs/spec/<area>.md`)

An area is a durable part of the product, not a folder and not a task.

```markdown
# Card Editor

About: The form where a card's text and fields are edited.

## save-closes

An explicit "Save" closes the editor; autosave keeps it open.
Why: the result shows in the list; the editor is a visit, not a place to stay.
Done: Edit a card and press Save -> the editor closes and the list shows the new text.
```

A rule states what must stay true whoever checks it: observable behavior, an external constraint, or a deliberate design choice. Code structure belongs in an ADR; shared terms belong in `CONTEXT.md`; one-off implementation details belong nowhere here.

A rule is addressed as `area#rule`. Both `area` and `rule` use lowercase ASCII letters, digits, and `-` (`^[a-z0-9][a-z0-9-]*$`). Name the behavior, not where it first appeared (`no-project-row`, not `card-no-project-row`).

## The task draft (`<task>/spec.md`)

Tasks with lasting product rule changes author `<task>/spec.md` during discovery or Stage 3 (`plan`) (omit it or write `none` when no rules change). When present and non-`none`, it requires:

1. A `# Title` heading.
2. A non-empty `## Why` section explaining why this change exists.
3. A `## Spec` section containing either the single word `none` or one or more rule delta entries (`+`, `~`, or `-`).

```markdown
# Card Editor Save Behavior

## Why

Users expect explicit Save to finish editing, while background autosave must not interrupt typing.

## Spec

+ card-editor#save-closes
About: The form where a card's text and fields are edited.
An explicit "Save" closes the editor; autosave keeps it open.
Why: the result shows in the list; the editor is a visit, not a place to stay.
Done: Edit a card and press Save -> the editor closes and the list shows the new text.
Done: Trigger autosave while editing -> changes persist and the editor stays open.

~ user-events#period-default
The activity log opens on "All time" instead of the last 7 days.
Why: admins inspect full history first.
Done: Open the activity log with no filter -> all historical entries are shown.

- card-editor#keeps-draft
Why: no local draft is needed once explicit Save closes the editor cleanly.
```

Entry rules:

- First line of an entry is strictly `<op> <area>#<rule>` (`+`, `~`, or `-`) with no trailing summary on the header line.
- `+ area#rule` adds a rule. It requires a non-empty `Why:` line, at least one body description line, and at least one `Done:` scenario line. If `<area>` does not exist in `docs/spec/` yet, include `About:` on the first entry for that area.
- `~ area#rule` modifies an existing rule. It requires `Why:` and replaces the body (and replaces `Done:` scenarios if any `Done:` lines are given; omits `Done:` to keep existing scenarios).
- `- area#rule` removes an existing rule. It requires `Why:`. Removing the last rule keeps the area file.
- Write `none` as the only non-empty line under `## Spec` when no lasting product rules change.
- Keywords `About:`, `Why:`, `Done:` are English; rule descriptions use the project's language (see [environment-contract.md](../../plan/references/environment-contract.md)).

## Commands

```bash
runweld spec list                         # List all product rules in docs/spec/
runweld spec show <area#rule>             # Show one rule and its archive history
runweld spec start [TASK_ID]              # Create <task>/spec.md draft
runweld spec check [TASK_ID] [--base REV] # Validate <task>/spec.md against docs/spec/
runweld spec apply [TASK_ID]              # Apply approved spec.md to docs/spec/ (during review)
```

`runweld spec check` (and automatically `plan compile|review|approve`) validates structure, verifies `+` does not collide with existing rules, verifies `~`/`-` target existing rules, and records the verified digest. `runweld plan approve` (Iron Gate #1) atomically approves `<task>/spec.md` together with `<task>/plan.md`. During `review`, `runweld review start` (or `runweld spec apply`) applies the approved delta to `docs/spec/`, updates `docs/spec/README.md`, archives modified/removed rules under `docs/spec/archive/`, and commits `docs/spec/` on the task branch.
