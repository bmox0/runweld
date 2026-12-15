---
status: accepted
---

# Organize `src/runweld/` into strictly acyclic architectural layers

As Runweld grew through v11, domain rules, CLI command handlers, execution runtime, SQLite persistence, and Git helpers accumulated mutual imports across packages (`cli <-> engine`, `cli <-> ui`, `engine <-> ui`, `factory <-> state`, `factory <-> git_ops`, `git_ops <-> state`). `engine/runner.py` reached over 3,000 lines, `state/db.py` combined DDL, OS process probing, and all entity repositories, and `engine/results.py` imported `cli.parser.build_parser` to apply guarded stage results.

We separate `src/runweld/` into five strictly unidirectional layers enforced by an automated AST test (`test/cli/architecture-layers.test.sh`):

1. **Layer 0 — Core (`errors.py`, `core/`):** Pure domain primitives (`models`, `schema`, `io`, `machine`, `structured`). Imports only the Python standard library and `errors.py`.
2. **Layer 1 — Infrastructure (`guides/`, `prompts.py`, `runners/`, `git_ops/`, `factory/`, `state/`, `spec/`):** External adapters and storage depending only on Layer 0 (plus strictly one-way `git_ops <- factory`, `git_ops <- state`, `git_ops <- spec`). `state/` is decomposed into `connection.py`, `process.py`, `ui_meta.py`, `repos/{registry,tasks,runtime}.py`, `store.py`, and the thin `db.py` facade. `runners/` and `guides/` remain self-contained public extension points.
3. **Layer 2 — Workflow (`workflow/`):** All nine workflow stage rules, revisions, task workspace setup (`workspace.py`), completion reports (`report.py`), and shared in-process stage command dispatch (`dispatch.py`). Depends only on Layers 0–1; never imports `engine/`, `ui/`, or `cli/` and never prints directly to stdout.
4. **Layer 3 — Engine (`engine/`):** Autonomous execution runtime (`handoff.py`, `attempts.py`, `stages/{drafting,build,review,judge}.py`, thin `runner.py`, `supervisor.py`, `worker.py`, `results.py`, `status.py`, `sessions.py`, `herdr.py`, pure `next_router.py`). Applies guarded results through `workflow.dispatch` and probes UI daemon liveness through `state.ui_meta`; never imports `cli/` or `ui/`.
5. **Layer 4 — Interfaces (`ui/`, `cli/`):** Thin presentation adapters. `ui/` serves the read-only loopback observatory and never imports `cli/`. `cli/commands/` parses arguments, delegates to `workflow/` or `engine/`, and formats text/JSON output; `cli/parser.py` reuses `workflow.dispatch.register_stage_subparsers` so stage argument definitions live in one place.

Keeping compatibility facades (`state/db.py`, `factory/models.py`, `state/schema.py`, `engine/structured.py`, `engine/report.py`) preserves documented extension paths and internal test hooks while guaranteeing zero cross-package cycles. Any future import violating the layer matrix fails `scripts/test`.
