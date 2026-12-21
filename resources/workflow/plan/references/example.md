# Plan: Rebind keyboard shortcuts in Settings

A worked example: the territories and commands are made up. It compiles cleanly with `runweld plan compile`.

Clarify: done
Prototype: `$RUNWELD_STATE_DIR/tasks/personal/app/2026-12-07-shortcut-rebinding/artifacts/settings-shortcuts.html`, variant B

## Result

Shortcuts cannot be changed. In Settings → Shortcuts the user sees every action with its key combination,
records a new combination for any of them, is told when a combination is
taken, and can reset one or all to the defaults. A new binding works at once
and survives a restart.

## Approach

Bindings become user data. The defaults stay in code; the user's overrides are
stored with the other settings and laid over the defaults at start. The panel
edits overrides only.

- Overrides, not a copy of the whole map — new default shortcuts still reach a
  user who changed something else.
- A taken combination blocks saving and names the other action; no silent
  swap — chosen in the prototype review (variant B).
- Recording takes the next full combination; a lone modifier is ignored.

## Out of scope

- System-wide shortcuts.
- Import and export of bindings.
- Two-step chords.

## Phases

### Phase 1: Overrides store

Keep the user's overrides with the other settings, lay them over the defaults at
start, and offer read, change and reset (`getBindings()`, `setOverride(action, keys)`, `reset(action?)` and change event). True when a saved override is active
after a restart and a reset brings the default back.
Territory: src/shared/shortcuts/, src/main/settings/
Waits: none

### Phase 2: Shortcuts panel

The Settings tab from the prototype: the list, recording, the "taken" message,
reset one and reset all. Uses `getBindings()`, `setOverride(action, keys)` and `reset(action?)` from Phase 1.
Territory: src/renderer/settings/shortcuts/
Waits: 1

### Phase 3: Live rebinding

The app listens to `getBindings()` and its change event from Phase 1, so a change applies without a restart. Runs in parallel with Phase 2.
Territory: src/renderer/keyboard/
Waits: 1

## Checks

- Every phase: `pnpm test`, `pnpm lint`, `pnpm typecheck`, on its own territory
  while other phases run.
- After all phases: the same commands on the whole project; a review; e2e in the running Electron app through browser-test
  at 1280 and 1920 px.

The [companion run file](../../run-file/references/example.run.toml) binds scoped test, lint and typecheck commands to each phase and specifies the five automated scenarios. The full commands run during integrated Review.

## Done

1. Settings → Shortcuts → "New task" → Record → ⌘⇧N → the row shows ⌘⇧N, and ⌘⇧N opens a new task.
2. Record ⌘K for "New task" while ⌘K opens search → "⌘K is taken by Search", and Save is disabled.
3. Restart the app → ⌘⇧N still opens a new task.
4. Reset on the row → the default comes back and works; Reset all → every row is back to its default.
5. Press ⌥ alone while recording → nothing is recorded.
6. Open Shortcuts → it reads like the rest of Settings — you check
