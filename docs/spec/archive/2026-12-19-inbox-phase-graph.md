# Phase dependencies in Session and Final Report v1

## Why

A single current phase hides parallel work. A list of completed phases cannot tell a reader which prerequisites each phase had. Each publication should stand on its own, even after missed updates or when only the report is available.

## Spec

+ inbox#phase-snapshots
When Session progress is enabled and the plan has a complete graph, every Ingest v1 Session includes the full `progress.phases` array in plan order. Each item contains only `id` (the plan's integer `n`), sanitized `title`, recorded `status` and `waits` (direct prerequisite IDs). An explicit empty list identifies a root. Preserve direct links exactly, including forward references. Never derive links from order or add transitive links.
A graph has unique positive integer IDs and an explicit list of distinct IDs for every phase. Booleans, self-links, missing targets and cycles are invalid. With no phases or incomplete or invalid source dependencies, omit the entire graph extension and keep the legacy summary. Reject explicitly malformed graph payloads.
Keep all progress fields. With a graph, `phases_total` equals its size and `phases_done` counts exactly the `done` items. `current_phase` describes the first unfinished phase with its original `n`, title and status, or is null when none remains. Excluding `progress` from `[inbox].fields` removes the entire Session field. Report delivery preserves recorded dependencies independently of that selection and attachment mode.
Why: Full snapshots let readers follow concurrent phases by ID across gaps in Session sequence numbers while preserving existing privacy choices.
Done: Send successive Sessions for 1 → {2, 3} → 4 -> higher Session seq values show both branches running and finishing independently, with matching counts and only [2, 3] on phase 4.
Done: Disable progress and send both payloads -> the Session omits progress and the ready report retains every recorded dependency for the same letter.
Done: Inspect the offline Inbox schema and send a plan with sensitive titles -> the schema describes the optional v1 fields and the Session exposes no local paths, credentials or internal phase data.

+ final-report#phase-dependencies
Final Report v1 records the complete direct dependencies described by `inbox#phase-snapshots` at closure. Each phase in `recorded_facts.phases` and the ready `changes` section keeps its existing `id`, `title`, `status`, `summary` and `commits`. Include `waits` on every phase when the graph is known, using the same numeric IDs as Session. Otherwise omit it everywhere. Preserve commit attribution.
Legacy facts and reports without dependencies remain valid through retry and cleanup refresh. Never infer missing roots or backfill from a later plan. The offline report schema describes both shapes. Validation rejects mixed presence, invalid graphs and deviations from available recorded facts.
Why: A portable report must preserve the actual plan even when live progress was hidden or the original task is no longer available.
Done: Close the same four-phase task -> the ready changes and recorded facts match the final Session by phase ID and direct dependencies, including [] on phase 1.
Done: Check a report with one missing waits list, a cycle or a valid edge changed from frozen facts -> each check fails with a phase diagnostic. Recheck an unchanged legacy report after refresh -> it passes without invented links.
