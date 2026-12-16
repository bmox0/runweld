---
name: writing-guides
description: Rules for authoring and registering workflow guides, role instructions, and reference documents in Runweld.
---

# Writing Guides

Every instruction document in Runweld lives in `resources/` (`workflow/`, `agents/`, `references/`, `prompts/`). Keep instructions concise, imperative, and faithful to the live CLI in `src/runweld/cli/parser.py`.

## Layout and registration

- **Stage guides** (`resources/workflow/<topic>/GUIDE.md`): registered in `STAGE_GUIDES` in `src/runweld/guides/loader.py`, displayed by `runweld <stage> guide`, `runweld next --details`, and injected into Stage 1–3 planner prompts.
- **Topic guides** (`resources/workflow/<topic>/GUIDE.md` or `resources/references/*.md`): registered in `TOPIC_GUIDES` in `src/runweld/guides/loader.py`, displayed by `runweld help guide <topic>`.
- **Role guides** (`resources/agents/<role>.md`): registered in `ROLE_GUIDES` in `src/runweld/guides/loader.py`, displayed by `runweld help role <role>` and injected into `resources/prompts/*.md` (`{{role_guide}}`).
- **Prompt templates** (`resources/prompts/*.md`): rendered by `src/runweld/prompts.py` for autonomous IoC runners (`planner`, `handoff`, `implementer-*`, `reviewer`, `verifier`, `judge`, `lander`, `reporter`).

## Frontmatter, links, and budgets

1. Every `resources/workflow/*/GUIDE.md` and `resources/agents/*.md` starts with YAML frontmatter containing `name` (matching directory/file stem) and `description`. Do not add host-specific keys (`tools`, `model`, `disable-model-invocation`, `user-invocable`).
2. Add a word budget entry in `scripts/word-budgets.txt` for every Markdown file under `resources/{workflow,agents,references}/`.
3. Run `scripts/check` and `scripts/test` after any guide change to verify links (`R1`), CLI command names (`R2`), retired tokens (`R3`), budgets (`BUDGET`), and frontmatter (`FRONT`).
