# Ui

About: Local desktop read-only task dashboard served by `runweld ui`

## command-and-server

`runweld ui [start|stop|status|serve|open] [--port N] [--no-open]` manages a single global Python stdlib HTTP dashboard daemon bound strictly to `127.0.0.1` (default port `7340`) serving all registered factories and projects from `$RUNWELD_STATE_DIR/runweld.db`, opening the browser unless `--no-open` is passed, and shutting down cleanly on SIGINT/SIGTERM.
Why: One loopback daemon gives cross-project visibility without starting a separate server per repository or adding external dependencies.
Done: Running `runweld ui start --port 0` / `runweld ui serve --port 0` binds `127.0.0.1:<port>`, serves HTTP 200 on `/`, `/healthz`, and `/api/state`, and stops cleanly via `runweld ui stop` or SIGINT.

## read-only-live-state

The `/api/state` endpoint reads factories, linked projects, and tasks from `$RUNWELD_STATE_DIR/runweld.db` (SQLite WAL), computes each task's `next` actions, human-checkpoint flags, and global `needs_human` summary, loads task markdown artifacts (`spec.md`, `plan.md`, `summary.md`, `guide.md`, `notes.md`, `judge.md`) using direct `O_NOFOLLOW` reads, returns an ETag hash for 304 caching, and never mutates task state or Git repositories.
Why: Live smart polling keeps parallel tasks across all projects up to date without resetting graph pan/zoom or risking out-of-band state corruption.
Done: Polling `/api/state` returns valid multi-project JSON with `If-None-Match` returning 304 when unchanged and 200 after a task advances stages; zero files are modified.

## cockpit-layout

The desktop dashboard opens on a project overview. Waiting on you, In progress, and Completed are mutually exclusive groups. Finished, merged, and cancelled tasks belong to Completed. The group can collapse while active work remains. The header shows each nonzero waiting or working count and an Auto-refresh control with a paused state. Cards use neutral borders and status badges. The Runweld mark and project breadcrumb lead back to the overview. A task link opens its current stage directly and collapses the sidebar to an icon rail that the user can expand.
Why: The overview identifies the next task to open without requiring the operator to visit every workspace.
Done: Open a project with a checkpoint, a running build, and a completed task. Each appears once, both active counters match their groups, and a zero counter disappears. Open the build directly and return to the overview.

## stage-workspace

Each task shows its goal, branch, primary and secondary executors, manifest, task history, and copyable next command. The timeline distinguishes completed, waiting for a person, running, future and skipped stages. Rounds appears only when a round exists. Selecting a stage changes the view while preserving the actual workflow stage. The A3 workspace puts selectable stage artifacts on the left, the selected content in the center, and stage history on the right. Widgets scroll independently with thin scrollbars. Missing or future records have explicit empty states.
Why: The operator can investigate an earlier stage without advancing the task or losing context.
Done: Inspect an earlier stage and a future stage, then return to the active stage. Open the manifest and both history views. Scrolling a long document leaves the timeline, stage history and page in place.
Done: On tasks before and after plan approval, open `run.toml` in a full-height right drawer with one header, the matching Editable or Frozen badge, highlighted TOML also visible in the Plan viewer, and Copy that preserves the source verbatim.
Done: On standard and wide desktops, buttons are pill-shaped except for Stage artifacts list choices, which have 6 px corners and a subtle fill without a visible border on hover or when selected. Status backgrounds have a subtle matching tint near 10% opacity, and completed and adjacent arrows are legible. Green means completed, orange means waiting for a person, and blue means running. Keyboard focus is visible within the shape of the control.

## stage-evidence

Grill shows questions and answers in the center and the interview outcome alongside history. Prototype allows selection and isolated interactive preview of HTML artifacts, including fullscreen and opening a separate tab. Spec shows the specification with its status on the document. Plan allows switching among the summary, plan and run manifest. Text artifacts support reading and copying the source.
Stage artifacts puts the stage overview shortcut first, when present. Mixed or long lists use keyboard-operable groups with counts and omit empty groups. Short lists of one type stay flat. Crowded groups start closed unless they contain the selected artifact. The Diffs group includes .diff and .patch files regardless of extension case and one drawer shortcut per recorded SHA in Review fix, Build phase and Round reports. Finding source lines stay outside Diffs. Each group keeps the original file order, names and paths. Polling preserves selection, focus and open groups, and a link to a hidden artifact reopens its group.
Why: The main evidence and its context can be read together without duplicate status panels.
Done: Switch between two HTML artifacts, expand and restore the preview, then open it separately. Read a spec and switch among all three plan documents. Selecting a file only changes the central content; unavailable files have an explanatory state.
Done: Open a Review with images, briefs, source-line findings and patches. Collapse Images with the keyboard and let the dashboard poll without losing focus or the selected item. Follow a capture or finding link into a closed group and check that it opens the exact artifact. Open a recorded commit in the drawer and a patch file in the file viewer.
Done: In Rendered Markdown, check that inline code is orange and bordered even inside emphasis and link labels, fenced code stays in a separate bordered block, and Source and Copy preserve the original text.
Done: Open a patch artifact and a Markdown code fence labeled diff or patch, then check that additions are green, deletions red, headers distinct from context, and Copy preserves the source verbatim.

## phase-board

Build shows the task's phase briefs on the left, its dependency graph and selected phase details in the center, and stage history on the right. The board supports free panning from empty space, zoom at the pointer, fit to view, fullscreen and keyboard phase selection. Nodes show the phase title, executor, duration when recorded, and status. A neutral rounded selection border preserves status color. At a fixed window size, selecting a phase keeps the graph height and camera position stable. The details below list territory files on the left and group the report, grants, checks, decisions and commits compactly.
Why: Following a dependency should not move the graph or hide whether a selected phase is running or done.
Done: Pan, zoom and select completed, running and waiting phases by pointer and keyboard. Switching from a detailed report to an empty report keeps graph height, pan and zoom stable. Only phase details and the selection marker change. Pause or refresh the dashboard and retain the selected phase and file.

## review-and-acceptance

Review shows cycle checks, findings filtered by severity, verification evidence and fix cycles, with its summary below the stage history. A finding opens its recorded file and line. Judge shows verdicts, judge report, questions and land evidence. Rounds shows each round's brief and outcome. Human Gate shows the guide, expandable notes and acceptance summary beneath history. Finish displays the recorded integration outcome and cleanup.
Why: The operator can trace a finding through verification and acceptance using the records for that task.
Done: Filter a review to defects, follow a file-and-line link, inspect a judge decision and its round, expand a gate note, and inspect a finished task. Distinguish missing evidence and skipped checks from passing results.

## commit-inspection

A recorded commit opens its actual read-only diff for the task repository. The operator can explicitly open that diff in the configured Git editor on a supported local host or download a patch. An unavailable commit or editor produces an English explanation. Reading the dashboard and refreshing it never launches an editor. Previewing an artifact cannot trigger a host action or modify workflow state, files in the project, or Git history.
The commit drawer shows the subject and full SHA, an independently scrollable changed-file list with additions and deletions, and the selected file's hunks. The keyboard-operable file list becomes a picker on narrow screens. Unified and Side by side show independent old and new line numbers, preserve the selected file when switching, and mark additions and deletions. Source shows the original whole patch without restructuring it, including when the patch format cannot be shown in the review views. Binary and metadata-only changes stay identifiable without invented line changes.
Why: A phase report can be checked against the change that produced it, including on hosts where native editor launch is unavailable.
Done: Select a real phase commit, move among changed files and hunks, and compare its numbered Unified and Side by side views. Compare Source and the downloaded patch with Git. Explicitly open it using a test editor. Try an unavailable commit and an unavailable editor; the user can continue inspecting the task.

## english-interface

All dashboard-owned text and shipped demonstration content are in English, including navigation, badges, dates and durations generated by the UI, tooltips, accessibility names, copy feedback, empty and error states, and fallback labels. Project-authored goals, notes, files, commands, commit subjects and patches are displayed as recorded.
Why: The operator wants one English interface and needs to recognize the original evidence.
Done: Walk every stage and demo scenario in the English prototype. In the running dashboard, open a task containing a non-English note and file; their original text appears inside English controls and messages.
