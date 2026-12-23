# Spec

About: Optional product specifications authored in `<task>/spec.md`, approved atomically at Iron Gate #1, and applied to `docs/spec/`.

## unified-spec-and-plan-gate

Product rule changes (`+`, `~`, `-`) are authored in `<task>/spec.md` during preparation (`runweld spec start` and `runweld spec check`). Only an absent `<task>/spec.md`, an untouched starter template, or an explicit bare `none` under `## Spec` counts as no product rule changes; a partially edited template or leftover placeholder entry fails validation rather than silently degrading to `none`. Importing an external plan without `--spec` preserves any existing `<task>/spec.md`. Otherwise `plan compile`, `plan review`, and `plan approve` validate `<task>/spec.md` against the base commit's `docs/spec/`, bind the validated spec into the review revision, and approve spec and plan atomically at Iron Gate #1.
Why: Validating and approving product contracts alongside the plan prevents silent rule loss without adding a separate human gate before planning.
Done: Draft `<task>/spec.md` with `+ area#rule` -> invalid drafts and leftover template placeholders block `plan compile` and `plan approve` (never degrading to `none`), editing `spec.md` after `plan review` invalidates the revision, `plan import` without `--spec` preserves an existing `spec.md`, and `plan approve` atomically approves both spec and plan while absent, untouched template, or explicit `none` succeeds cleanly.

## project-language

Product specifications, plans, Done cases, and `docs/spec/` rules are written in the project's configured language (`**Language.**` in `AGENTS.md`, otherwise the language of existing `docs/spec/` files, otherwise asked once), while conversation replies follow the human's language.
Why: Product specifications stay consistent for every person and agent working in the repository.
Done: In a repository whose `AGENTS.md` specifies `**Language.** English`, run discovery, spec, and planning in another conversation language -> `<task>/spec.md`, `<task>/plan.md`, and applied `docs/spec/` rules are written in English.

## deterministic-apply

`runweld spec apply` (invoked automatically when review starts) deterministically applies approved `+`, `~`, and `-` entries from `<task>/spec.md` to `docs/spec/<area>.md`, updates `docs/spec/README.md`, and commits the `docs/spec/` update on the task branch; `runweld spec show` reads rule change history from Git.
Why: Deterministic updates keep `docs/spec/` authoritative without archive directories, while Git history preserves every rule change.
Done: Advance a task with an approved spec into `review` -> `docs/spec/<area>.md` and `docs/spec/README.md` update cleanly with no archive directory created, and `runweld spec list` and `runweld spec show <area#rule>` report the rule and its Git history.
