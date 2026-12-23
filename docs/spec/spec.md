# Spec

About: Optional product specifications authored in `<task>/spec.md`, approved atomically at Iron Gate #1, and applied to `docs/spec/`.

## unified-spec-and-plan-gate

Product rule changes (`+`, `~`, `-`) are authored in `<task>/spec.md` during discovery or `plan` (using `runweld spec start` and `runweld spec check`). Only an absent `<task>/spec.md`, an empty/strictly untouched `SPEC_DRAFT_TEMPLATE`, or an explicit bare `none` under `## Spec` sets `spec.none = true`; any modified template (such as real rules appended while template comments or `example-area#rule-name` remain) is never silently treated as `none`, and leftover placeholder entries fail validation. `runweld plan import` without `--spec` preserves any existing `<task>/spec.md` rather than clobbering it. Otherwise `runweld plan compile`, `runweld plan review`, and `runweld plan approve` automatically validate `<task>/spec.md` against the base commit's `docs/spec/`, refusing invalid drafts. `runweld plan review` binds the live spec digest into `plan_revision`, and `runweld plan approve` (Iron Gate #1) atomically approves `<task>/spec.md` and `<task>/plan.md` together.
Why: Validating and approving product contracts atomically alongside the implementation plan keeps specs accurate without risking silent rule loss or forcing a separate human gate before planning.
Done: Draft `<task>/spec.md` with `+ area#rule` (including `About:`, statement, `Why:`, and `Done:`), confirm invalid drafts and leftover template placeholders block `plan compile` and `plan approve` (never degrading to `none`), confirm editing `spec.md` after `plan review` invalidates the revision, confirm `plan import` without `--spec` preserves an existing real `spec.md`, and verify `plan approve` atomically approves both `spec.md` and `plan.md` while absent, strictly untouched template, or explicit `none` succeeds cleanly.

## project-language

Product specifications, plans, Done cases, and `docs/spec/` rules are written in the project's configured language (`**Language.**` in `AGENTS.md`, otherwise the language of existing `docs/spec/` files, otherwise asked once), while conversation replies follow the human's language.
Why: Product specifications stay consistent for every person and agent working in the repository.
Done: In a repository whose `AGENTS.md` specifies `**Language.** English`, run discovery, spec, and planning in another conversation language and verify `<task>/spec.md`, `<task>/plan.md`, and applied `docs/spec/` rules are written in English.

## deterministic-apply

`runweld spec apply` (invoked automatically by `runweld review start`) parses `<task>/spec.md` with Runweld's built-in OpenSpec engine, applies approved `+`, `~`, and `-` entries to `docs/spec/<area>.md`, updates `docs/spec/README.md`, and commits the `docs/spec/` update on the task branch; `runweld spec show` reads rule change history from Git.
Why: One built-in parser and renderer keeps `docs/spec/` live and authoritative without archive bloat, while Git history preserves every rule change.
Done: Advance a task with an approved spec into `review`, confirm `docs/spec/<area>.md` and `docs/spec/README.md` are written cleanly with no `docs/spec/archive/` directory created, and verify `runweld spec list` and `runweld spec show <area#rule>` report the rule and its Git commit history.
