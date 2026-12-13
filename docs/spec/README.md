# Product Specification

- [build](build.md) (12 rules) — Autonomous and guided execution of an approved plan through phases, review, judge, rounds, and human gate.
- [distribution](distribution.md) (7 rules) — CLI installation, updates, factory repositories, project onboarding, and built-in help.
- [finish](finish.md) (4 rules) — Integrating an accepted task branch into the target branch and cleaning up task resources.
- [land](land.md) (3 rules) — Rewriting a judged task branch into clean, reviewable commits before the human gate.
- [planning](planning.md) (3 rules) — Discovery, bug reproduction, optional prototyping, and plan approval before execution.
- [run](run.md) (9 rules) — Configuration hierarchy (`factory.toml`, `project.toml`, `<task>/run.toml`), executor profiles, isolation, and mandatory checks.
- [spec](spec.md) (3 rules) — Standalone product specifications authored in `<task>/spec.md` and applied to `docs/spec/`.
- [ui](ui.md) (9 rules) — Interactive local desktop dashboard and control plane served by `runweld ui`.
- [validation](validation.md) (1 rule) — Portable checks and explicitly selected native-host evidence.
