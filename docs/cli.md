# Runweld v8 CLI Reference

Runweld v8 uses a strict **stage-first tree** (`runweld <base|stage> <action> [subaction]`) with **15 top-level commands** (6 base commands + 9 ordered workflow stages) and zero dual-purpose commands.

Every task runs in its own isolated git worktree (`.runweld/trees/<id>`), branch (`runweld/<id>`), port, editable `run.toml` (frozen at `plan approve`), and `state.json`, so multiple parallel agent tabs never interfere. Inside a task worktree, `TASK_ID` is auto-detected from `cwd`.

## Base commands (6)

- `runweld help [PATH...]` — uniform terminal help (`help <cmd> [sub]` == `<cmd> [sub] --help`), `help agents`, `help guide <topic>`, `help role <implementer|reviewer|judge>`
- `runweld onboard check | apply [flags]` — inspect or apply checkout onboarding (`AGENTS.md`, `.gitignore`, `runweld.lock`, `.runweld/config.toml`)
- `runweld next [TASK_ID] [--details] [--json]` — progressive-disclosure router showing current stage, effective executors, ready parallel actions, and verbatim DevSkills 5.0.2 instructions
- `runweld task start|list|status|setup|path|handoff|complete|cancel` — manage isolated task worktrees, per-task `run.toml`, herdr/session build handoff (`--kind herdr --workspace ID --pane ID`), and early closure
- `runweld admin update {cli|project} | run {show|check} | executor show` — CLI updates, config validation, and executor inspection
- `runweld ui [TASK_ID] [--port N] [--no-open]` — launch the local read-only desktop dashboard (`127.0.0.1`) with horizontal 9-stage pipeline and interactive SVG Phase DAG

## Ordered workflow stages (9)

1. **`grill`**: `start | save | done | skip | guide` and bug branch `grill bug {start|save|done|guide}` (no `skip`, requires `--command` and `--artifact`)
2. **`prototype`**: `start | save | done | skip | guide` (`done` requires an existing `--artifact`)
3. **`spec`** *(OpenSpec: what & why)*: `list | show | start | check | approve | apply | guide` — separate `<task>/spec.md` approved before planning; `apply` guarded to `review`
4. **`plan`** *(how)*: `start | compile | review | approve | base | guide` — mandatory (no `plan skip`); `plan approve` immediately opens `build`
5. **`build`**: `start | phase {start|brief|report|done} | owner | grant | decision | round {start|brief|report|done} | guide`
6. **`review`**: `start | checks record | brief | finding | complete | verify {brief|result|browser} | fix {start|brief|report|done} | guide`
7. **`judge`**: `brief | answer | verdict {pass|round|question|evidence-owed} | land {backup|verify|accept-diff|revert} | guide`
8. **`human-gate`**: `page {write|show} | note {add|edit|drop} | accept | guide`
9. **`finish`**: `apply | link | confirm | cleanup | guide`
