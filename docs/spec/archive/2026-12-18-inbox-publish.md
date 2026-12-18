# Runweld Inbox Ingest Contract & Opt-In Publisher

## Why

Operators want to follow Runweld task progress and read ready Final Reports from a separate mobile Inbox app (`runweld-inbox`) without exposing local machine paths, credentials, or write controls, and without ever blocking local CLI commands or autonomous execution when the remote Inbox is offline or unconfigured.

## Spec

+ inbox#ingest-v1-contract
About: Versioned one-way read-only HTTPS publication of canonical task session status and ready Final Reports to an external Runweld Inbox.
Runweld defines a strictly one-way, versioned HTTPS Ingest v1 contract consisting of two idempotent `PUT` endpoints (`PUT <url>/v1/ingest/tasks/<encoded_letter_id>/session` and `PUT <url>/v1/ingest/tasks/<encoded_letter_id>/final-report`) and a read-only authenticated connectivity probe (`GET <url>/v1/ingest/ping`). Every task maps to one dated `letter_id` (`<factory>/<project>:<YYYY-MM-DD>-<task_id>`), RFC 3986 percent-encoded as a single path segment so `/` and `:` never split path components.
Requests authenticate with `Authorization: Bearer <token>`, declare `X-Runweld-Contract-Version: 1` and a per-delivery trace ID, and refuse HTTP redirects so credentials never cross origins.
The Session payload carries a canonical envelope (`contract_version`, `kind`, `letter_id`, `recipient`, `factory`, `project`, `task_id`, `folder`, `seq`, `sent_at`, `status`, `stage`, `display_state`, `updated_at`, `created_at`, `last_activity_at`, `final_report_status`, `final_report_revision`, `notify_hint`, `notify_key`) plus only allowlisted, sanitized fields selected by `[inbox].fields` (`goal`, `reason`, `progress`, `questions`, `summary`, `integration`, `stats`). It never embeds raw `/api/state`, machine-local paths, shell commands, logs, process IDs, `hc` terminals, or secrets.
The Final Report payload wraps the validated `final-report.json` v1 document once `status` is `ready` (and on subsequent cleanup-refresh or regenerated `ready` revisions). Under `attachments = "inline"` it preserves validated inline screenshots; under `attachments = "none"` it omits image bytes by replacing screenshot items with contract-valid `unavailable` entries so the embedded report remains strictly schema-valid.
`runweld inbox schema --json` prints the complete v1 contract descriptor offline.
Why: External mobile readers need one deterministic, versioned, host-path-free push contract that merges live progress and the Final Report into a single letter without querying or controlling local Runweld.
Done: With no network or registered factory, run `runweld inbox schema --json` -> returns contract version `1`, endpoints, percent-encoding rule, allowed fields, `notify_hint` values, attachments modes, and forbidden data rules.
Done: Publish a task with a local path inside its goal and a ready Final Report containing an inline PNG to a loopback ingest stub under `attachments = "inline"` and `attachments = "none"` -> both PUTs hit percent-encoded `<letter_id>` paths, zero host paths or secrets survive, `inline` preserves valid image bytes, and `none` strips bytes while passing `final-report` contract validation.

+ inbox#opt-in-config-and-secrets
Inbox publication is opt-in per factory and disabled by default (`[inbox].enabled = false`). Portable policy lives in `factory.toml` (`enabled`, `url`, `recipient`, `fields` allowlist, `attachments = "inline" | "none"`), and individual projects may opt out via `[inbox].enabled = false` in `projects/<slug>/project.toml`.
Non-loopback Inbox URLs must use `https://` with no embedded credentials, query string, or fragment; `http://` is permitted only for loopback hosts (`127.0.0.1`, `localhost`, `[::1]`) used in local fixtures.
Secret keys (`token`, `bearer_token`, `secret`, `api_key`, `password`, `authorization`) are rejected in `factory.toml` and `project.toml`. The bearer token lives exclusively in machine-local `$RUNWELD_STATE_DIR/local/<factory>/inbox.toml` with file mode `0600`, is supplied via `--token-stdin` or `--token-env` rather than raw CLI value flags, and is never committed, logged, exposed in `runweld ui`, or written into task briefs, handoffs, or reports.
Why: Factory repositories are Git-tracked and shared across machines, while bearer tokens are machine-local secrets and publication must never happen silently.
Done: Start a task in a factory without `[inbox]` configured -> zero outbox items are enqueued and zero HTTP requests are attempted.
Done: Attempt to configure a non-loopback `http://` URL or place `bearer_token` inside `factory.toml` or `project.toml` -> validation rejects both with actionable errors; configure a valid URL via `--token-stdin` -> policy is written to `factory.toml` without secrets and the token is written to `local/<factory>/inbox.toml` with mode `0600`.
Done: Opt out one project with `runweld inbox disable -p <project>` inside an enabled factory -> tasks in that project enqueue zero outbox rows while sibling projects in the same factory still publish.

+ inbox#durable-nonblocking-delivery
For enabled factories (excluding opted-out projects), every task creation, task state mutation, runtime status transition, and Final Report ready or cleanup-refresh update atomically enqueues a coalesced SQLite `inbox_outbox` row keyed by `(task_pk, kind)` (`session` or `final_report`) and non-blockingly wakes the execution daemon.
The execution daemon drains due outbox entries asynchronously in a dedicated background pass without blocking local CLI commands, supervisor reconciliation, merges, or cleanup. Transient failures (unreachable host, timeout, `408`, `429`, `5xx`) retry with bounded exponential backoff respecting `Retry-After`; missing local tokens or `401`/`403` auth errors pause delivery with sanitized diagnostics; permanent `4xx` payload errors record a sanitized failure without tight retry loops.
Runweld computes deterministic `notify_hint` and idempotent `notify_key` values so retries, coalesced updates, and cleanup-only Final Report refreshes do not trigger duplicate notifications.
Why: Local engineering work must remain fast and unaffected when the remote Inbox is offline, unauthenticated on another machine, or returning errors, while still converging reliably without notification spam.
Done: Enable Inbox pointing at an unreachable loopback port, run multiple task state transitions and cancel/close the task -> every local CLI command succeeds immediately, SQLite coalesces updates to one pending `session` row and one pending `final_report` row, and once the mock server starts, the daemon delivers both and marks them `delivered`.
Done: Remove `local/<factory>/inbox.toml` on an enabled factory and mutate task state -> local work succeeds without error, delivery pauses as `missing_token`, and zero network calls or secret leaks occur.
Done: Trigger a transient `503` retry and a post-ready cleanup refresh on a task -> retries reuse the same `notify_key`, and cleanup refresh preserves `final_report_ready` idempotency (`generated_at`-keyed) without generating a fresh alert key.

+ inbox#cli-management
Operators manage Inbox publication via `runweld inbox configure`, `status`, `test`, `sync`, `disable`, and `schema` (all supporting `--json`).
`configure` validates and saves portable `[inbox]` policy and optional `0600` local token; `disable` disables a factory or opts out a single project (`-p`) and optionally removes the local token (`--clear-token`); `status` reports effective policy, opted-out projects, token presence (never its value), outbox counts, and recent sanitized errors; `test` probes `GET /v1/ingest/ping` without mutating tasks or creating letters; `sync` enqueues and synchronously flushes selected tasks with bounded timeouts; `schema` outputs the v1 contract offline. `runweld daemon status` includes lightweight Inbox outbox counts with zero secrets.
Why: Operators need predictable, scriptable, secret-safe commands to configure, diagnose, test, flush, and disable Inbox publication across factories.
Done: Run `runweld inbox configure`, `test`, `status`, `sync`, `disable`, and `runweld daemon status --json` against a loopback mock server -> each command reports accurate JSON and human output, and the bearer token never appears in stdout, stderr, daemon logs, SQLite error text, or `runweld ui` `/api/state`.
