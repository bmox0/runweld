# Product Specification

- [build](build.md) (28 rules) — Building an approved plan: its phases, the E2E gate, the judge and the rounds, up to the human gate.
- [distribution](distribution.md) (8 rules) — The CLI delivers the selected release’s workflow instructions.
- [finish](finish.md) (5 rules) — Merging a plan's branch at the end of the pipeline, and what is left behind.
- [land](land.md) (4 rules) — Rewriting a plan's branch into the commits a reviewer reads, before the human gate.
- [planning](planning.md) (3 rules) — Interviewing, configuring a run and approving its execution summary.
- [run](run.md) (11 rules) — `<task>/run.toml` under `$RUNWELD_STATE_DIR/tasks/`, written before the plan: what a run may do, its checks, its isolation and how it ends.
- [spec](spec.md) (2 rules) — The project's rules in `docs/spec/` and the plans that write them.
- [ui](ui.md) (9 rules) — Local desktop read-only task dashboard served by `runweld ui`
- [usage](usage.md) (2 rules) — Session measurements through explicit transcript-format adapters.
- [validation](validation.md) (1 rule) — Portable checks and explicitly selected native-host evidence.
