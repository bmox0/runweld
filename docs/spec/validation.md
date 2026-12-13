# Validation

About: Portable checks and explicitly selected native-host evidence.

## portable-default

Default repository checks and unit/fixture tests run using only the shared runtime (Bash, Python 3.11+, Node, Git, and standard shell tools) without requiring installed AI agent CLIs or live model calls.
Why: Common validation must remain fast, offline, and independent of any host's installed AI clients.
Done: Run `scripts/check` and `scripts/test` in an environment with no `agy`, `codex`, or `opencode` binaries in `PATH` and verify all checks and tests pass without invoking any external AI client.
