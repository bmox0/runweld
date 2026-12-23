# Inbox

About: Versioned one-way read-only HTTPS publication of canonical task session status and ready Final Reports to an external Runweld Inbox.

## ingest-v1-contract

Runweld defines a strictly one-way, versioned HTTPS Ingest v1 contract with two idempotent `PUT` endpoints (`PUT <url>/v1/ingest/tasks/<encoded_letter_id>/session` and `PUT <url>/v1/ingest/tasks/<encoded_letter_id>/final-report`), an authenticated connectivity probe (`GET <url>/v1/ingest/ping`), and three host-level pairing/catalog endpoints (`POST <url>/v1/hosts/pair`, `PUT <url>/v1/hosts/factories`, and `POST <url>/v1/hosts/disconnect`). Every task maps to one dated `letter_id` — host-scoped `<host_id>@<factory>/<project>:<YYYY-MM-DD>-<task_id>` (with `host_id` matching `^[a-z0-9][a-z0-9_-]{1,31}$`) when host-paired, or legacy `<factory>/<project>:<YYYY-MM-DD>-<task_id>` in per-factory mode — RFC 3986 percent-encoded as one path segment (`@` -> `%40`, `/` -> `%2F`, `:` -> `%3A`).

Requests authenticate with `Authorization: Bearer <token>`, send `X-Runweld-Contract-Version: 1` and a per-delivery trace ID, and refuse HTTP redirects so credentials never cross origins. The Session payload carries a canonical envelope (contract version, letter/task identity, sequence and timestamps, status/stage, Final Report status/revision, and idempotent notification hint/key) plus only sanitized allowlisted fields selected by `[inbox].fields` (`title`, `goal`, `reason`, `progress`, `questions`, `summary`, `integration`, `stats`, where `title` is a single-line task title of at most 100 characters); it never includes raw dashboard state, machine-local paths, shell commands, logs, process IDs, terminal handles, or secrets. The Final Report payload wraps the validated `final-report.json` v1 document once `ready` (and on subsequent cleanup refreshes or regenerated revisions), always preserving embedded sanitized per-commit unified diffs while keeping validated inline screenshots under `attachments = "inline"` or replacing only screenshots with schema-valid `unavailable` entries under `attachments = "none"`. `runweld inbox schema --json` prints the complete v1 contract descriptor offline.
Why: External readers need one deterministic, versioned, multi-host, path-free push contract that delivers scannable short titles, live progress, and self-contained Final Reports with full commit diffs regardless of screenshot attachment mode.
Done: With no network or registered factory, run `runweld inbox schema --json` -> returns contract version `1`, ingest and host pairing endpoints, encoding rules, allowed fields including `title`, notification hints, attachment modes, and forbidden data rules.
Done: Publish a task with a short title, a goal containing a local path, and a ready Final Report containing an inline PNG and a commit diff to a loopback stub under `attachments = "inline"` and `attachments = "none"` -> both PUTs hit percent-encoded `<letter_id>` paths, zero host paths or secrets survive, Session includes `title` when allowlisted and omits it when excluded, `inline` preserves valid image bytes and diffs, and `none` strips only screenshot bytes while keeping commit diffs and schema validity intact.

## opt-in-config-and-secrets

Inbox publication is disabled by default until paired at host level or explicitly enabled per factory. Host pairing (`runweld inbox connect` or `runweld ui` General Settings) stores machine-local credentials and host metadata atomically in `$RUNWELD_STATE_DIR/local/inbox.toml` (`0600`, never committed) and enables publication across all factories on that host by default, while individual factories or projects can opt out (`[inbox].enabled = false`) and factories can still customize `fields`, `attachments`, or `recipient`. Without a host connection, legacy per-factory portable policy lives in `factory.toml` with its machine-local bearer token in `$RUNWELD_STATE_DIR/local/<factory>/inbox.toml` (`0600`).

Non-loopback Inbox URLs must use `https://` with no embedded credentials, query string, or fragment; `http://` is permitted only for loopback hosts (`127.0.0.1`, `localhost`, `[::1]`). Secret keys (`token`, `bearer_token`, `secret`, `api_key`, `password`, `authorization`) are rejected in `factory.toml` and `project.toml`, and bearer tokens or one-time connect codes never appear in Git repos, logs, UI responses, briefs, handoffs, or reports.
Why: Pairing a host once lets every factory publish without repeating boilerplate while keeping Git-tracked factory repositories secret-free and preserving per-factory/project opt-out and legacy fallback.
Done: Start a task with neither host Inbox nor `[inbox]` configured -> zero deliveries are queued and zero HTTP requests are attempted.
Done: Pair via `runweld inbox connect` -> `local/inbox.toml` is written `0600`, unconfigured factories publish automatically with host-scoped letter IDs, and setting `[inbox].enabled = false` on a factory or project skips publication for that scope.
Done: Supply a non-loopback `http://` URL or place a secret key inside `factory.toml` or `project.toml` -> validation rejects both with actionable errors; configure a legacy URL via `--token-stdin` -> policy saves to `factory.toml` without secrets and the token saves `0600` under `local/`.

## durable-nonblocking-delivery

For enabled factories (excluding opted-out projects), task creation, state transitions, runtime status changes, and ready or refreshed Final Reports durably queue coalesced updates per task and payload kind (`session` or `final_report`) and wake the daemon asynchronously; registering or removing factories or projects while host-paired also triggers a path-free catalog update (`PUT /v1/hosts/factories`).

The daemon drains pending deliveries in the background without blocking CLI commands, reconciliation, merges, or cleanup. Transient failures (unreachable host, timeout, `408`, `429`, `5xx`) retry with bounded exponential backoff honoring `Retry-After`; missing local tokens or `401`/`403` auth errors pause delivery with sanitized diagnostics; permanent `4xx` errors record a sanitized failure without tight retry loops. Deterministic notification hints and idempotent notification keys (scoped by `letter_id`) ensure retries, coalesced updates, and cleanup-only Final Report refreshes never trigger duplicate alerts.
Why: Local engineering work must stay fast and reliable even when the remote Inbox is offline, unauthenticated, or failing, while converging cleanly without notification spam.
Done: Point Inbox at an unreachable loopback port, run multiple task state transitions, and close the task -> every local CLI command succeeds immediately, updates coalesce to one pending session and one pending final report, and starting the stub server drains both to delivered.
Done: Remove the local token on a legacy-enabled factory and mutate task state -> local work succeeds without error, delivery pauses for missing credentials, and zero network calls or secret leaks occur.
Done: Trigger a transient `503` retry and a post-ready cleanup refresh -> retries reuse the same notification key, and cleanup refresh does not emit a fresh ready alert key.

## cli-management

Operators manage Inbox publication through `runweld inbox connect`, `disconnect`, `configure`, `status`, `test`, `sync`, `disable`, and `schema` (all supporting `--json`):
- `connect` exchanges a one-time connect code and server URL via `POST /v1/hosts/pair`, saves `0600` host credentials, resumes paused deliveries, and queues active non-opted-out tasks.
- `disconnect` sends a best-effort `POST /v1/hosts/disconnect` (unless `--no-remote`) and removes local host credentials.
- `configure` and `disable` manage legacy per-factory `[inbox]` policy, per-project opt-out, and optional per-factory tokens.
- `status` reports connection status, effective policies, opted-out projects, token presence (never values), queue counts, and recent sanitized errors.
- `test` probes `GET /v1/ingest/ping` without mutating tasks or creating letters; `sync` pushes the host catalog when connected and flushes selected tasks with bounded timeouts; `schema` outputs the v1 contract offline.
- `runweld daemon status` exposes lightweight Inbox queue counts with zero secrets.
Why: Operators need predictable, scriptable, secret-safe commands to connect, diagnose, test, flush, and disconnect Inbox publication across factories.
Done: Run `runweld inbox connect`, `test`, `status`, `sync`, `disconnect`, legacy `configure`/`disable`, and `runweld daemon status --json` against a loopback stub -> each reports accurate human and JSON output, and tokens or connect codes never appear in stdout, stderr, daemon logs, error text, or UI responses.

## phase-snapshots

When Session `progress` is enabled and the plan has a complete dependency graph, every Ingest v1 Session includes the full `progress.phases` array in plan order, where each item contains only `id` (the plan's integer `n`), sanitized `title`, recorded `status`, and `waits` (direct prerequisite IDs, `[]` for roots). Preserve direct links exactly (including forward references) without inferring links from order or adding transitive edges.

A valid graph has unique positive integer IDs and explicit distinct prerequisite lists with no booleans, self-links, missing targets, or cycles. With no phases or incomplete/invalid source dependencies, omit the graph extension and keep the legacy summary; reject explicitly malformed payloads. Keep `phases_total`, `phases_done`, and `current_phase` accurate; excluding `progress` from `[inbox].fields` omits the entire Session field while Final Report delivery still preserves recorded dependencies independently.
Why: Full phase snapshots let readers track concurrent phases by ID across skipped Session sequence numbers while honoring privacy field filters.
Done: Send successive Sessions for `1 -> {2, 3} -> 4` -> higher sequence payloads show both branches progressing independently with matching counts and only `[2, 3]` on phase 4.
Done: Exclude `progress` from `[inbox].fields` and send both payloads -> the Session omits `progress` while the ready Final Report retains every recorded dependency.
Done: Inspect the offline schema and send a plan with sensitive titles -> the schema documents the optional v1 fields and the Session leaks no local paths, credentials, or internal phase data.

## queued-progress

Convey automatic capacity waits in existing allowed Ingest v1 text fields without prompting the operator for a decision.
Why: A task waiting on local execution capacity needs slots to free up, not human intervention.
Done: Queue a task behind active work and inspect CLI, dashboard, and Inbox -> show `Queued` with wait reason, queue position, occupancy, and elapsed wait time without raising a human-decision alert; a partially running task stays `Running` with waiting phases identified.
