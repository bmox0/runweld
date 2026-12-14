# Spec

About: Standalone product specifications authored in `<task>/spec.md` and applied to `docs/spec/`.

## standalone-spec-stage

Every task passes through the standalone `spec` stage before `plan`. The task either authors lasting product rule changes (`+`, `~`, `-`) in `<task>/spec.md`, validates them against the base commit's `docs/spec/` with `runweld spec check`, and obtains human approval (`runweld spec approve`), or explicitly records why no product rules change (`runweld spec approve --none --reason "<reason>" --by <name> --words "<approval>"`).
Why: Separating *what & why* (`spec`) from *how* (`plan`) lets humans settle product contracts before designing implementation phases.
Done: Start a task, advance to `spec`, draft `<task>/spec.md` with `+ area#rule` (including `About:`, statement, `Why:`, and `Done:`), confirm `runweld spec check` rejects missing `About:` on a new area and accepts a valid draft, and verify `runweld spec apply` refuses before the `review` stage.
Done: Approve a spec with `runweld spec approve --digest <sha256> --by <name> --words "<approval>"` and verify that editing `<task>/spec.md` after reading invalidates the digest and refuses approval.

## project-language

Product specifications, plans, Done cases, and `docs/spec/` rules are written in the project's configured language (`**Language.**` in `AGENTS.md`, otherwise the language of existing `docs/spec/` files, otherwise asked once), while conversation replies follow the human's language.
Why: Product specifications and archives stay consistent for every person and agent working in the repository.
Done: In a repository whose `AGENTS.md` specifies `**Language.** English`, run discovery, spec, and planning in another conversation language and verify `<task>/spec.md`, `<task>/plan.md`, and applied `docs/spec/` rules are written in English.

## deterministic-apply

`runweld spec apply` (invoked automatically by `runweld review start`) parses `<task>/spec.md` with Runweld's built-in OpenSpec engine, applies approved `+`, `~`, and `-` entries to `docs/spec/<area>.md`, updates `docs/spec/README.md`, archives the task spec under `docs/spec/archive/`, and commits the `docs/spec/` update on the task branch.
Why: One built-in parser and renderer guarantees `spec check`, `spec apply`, `spec list`, and `spec show` always agree on rule structure and archive history.
Done: Advance a task with an approved spec into `review`, confirm `docs/spec/<area>.md`, `docs/spec/README.md`, and `docs/spec/archive/` are written cleanly, and verify `runweld spec list` and `runweld spec show <area#rule>` report the rule and its archive reference.
