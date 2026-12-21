"""Runweld native workflow guide & role loader."""

from __future__ import annotations

from pathlib import Path

from runweld.errors import RunweldError

# Map stage/guide/role names to Runweld's native workflow/, agents/, and references/ files
STAGE_GUIDES: dict[str, tuple[str, ...]] = {
    "clarify": ("workflow/clarify/GUIDE.md", "workflow/clarify/references/INTERVIEW.md"),
    "clarify-bug": ("workflow/bug/GUIDE.md",),
    "prototype": ("workflow/prototype/GUIDE.md",),
    "spec": ("workflow/spec/GUIDE.md", "workflow/spec/references/FORMAT.md"),
    "plan": ("workflow/plan/GUIDE.md", "workflow/plan/references/environment-contract.md"),
    "build": ("workflow/build/GUIDE.md",),
    "review": ("workflow/review/GUIDE.md", "workflow/review/references/CRITERIA.md", "workflow/build/references/gate.md"),
    "judge": ("agents/judge.md", "workflow/build/references/judge.md", "workflow/land/GUIDE.md"),
    "human-gate": ("workflow/build/references/rounds.md",),
    "finish": ("workflow/finish/GUIDE.md",),
}

TOPIC_GUIDES: dict[str, tuple[str, ...]] = {
    "factory": ("workflow/run-file/references/project-config.md",),
    "install": ("workflow/run-file/references/project-config.md",),
    "setup": ("workflow/run-file/references/project-config.md",),
    "onboard": ("workflow/run-file/references/project-config.md",),
    "run-file": (
        "workflow/run-file/GUIDE.md",
        "workflow/run-file/references/run-contract.md",
    ),
    "tdd": ("workflow/tdd/GUIDE.md",),
    "epic": ("workflow/epic/GUIDE.md",),
    "domain-modeling": ("workflow/domain-modeling/GUIDE.md",),
    "commit-work": ("workflow/commit-work/GUIDE.md", "workflow/commit-work/references/commit-message-template.md"),
    "retro": ("workflow/retro/GUIDE.md",),
    "verify": ("workflow/verify/GUIDE.md",),
    "browser-test": ("workflow/browser-test/GUIDE.md",),
    "handoff": ("workflow/handoff/GUIDE.md",),
    "writing-guides": ("workflow/writing-guides/GUIDE.md",),
    "vocabulary": ("references/VOCABULARY.md",),
    "codex": ("references/CODEX.md",),
    "sessions": ("references/SESSIONS.md",),
}

ROLE_GUIDES: dict[str, str] = {
    "implementer": "agents/implementer.md",
    "judge": "agents/judge.md",
    "prototyper": "agents/prototyper.md",
    "reviewer": "agents/reviewer.md",
    "scout": "agents/scout.md",
}

SPEC_STAGE_ADDENDUM = """
---
### OpenSpec Contract (Validated & Approved at Iron Gate #1 — `plan approve`)
Specification is authored alongside `plan.md` before Iron Gate #1:
- `<task>/spec.md` defines **what & why** (product rules, invariants, and verifiable Done scenarios; applied to `docs/spec/` at `review`). Omit or write `none` when no lasting product rules change.
- `<task>/plan.md` defines **how** to implement the change (phases, territories, checks, and Done scenarios).
Commands:
  runweld spec start [TASK_ID]
  runweld spec check [TASK_ID]
  runweld plan compile [TASK_ID]
  runweld plan review [TASK_ID]
  runweld plan approve [TASK_ID] --revision <REV> --by "<Human>" --words "<approval>"
""".strip()


def package_repo_root() -> Path:
    # src/runweld/guides/loader.py -> repo root is 3 levels up (or installed release root)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "resources" / "workflow").is_dir() and (parent / "resources" / "agents").is_dir():
            return parent
    return here.parents[3]


def resources_root() -> Path:
    return package_repo_root() / "resources"


def browser_tab_script() -> Path:
    candidate = resources_root() / "workflow" / "browser-test" / "tab.mjs"
    if candidate.is_file():
        return candidate
    raise RunweldError("missing-browser-tool", "tab.mjs browser helper not found")


def read_guide_file(rel: str, *, end_before: str | None = None) -> str:
    clean = rel.removeprefix("resources/")
    path = resources_root() / clean
    if not path.is_file():
        raise RunweldError(
            "missing-guide",
            f"guide file {rel!r} not found in Runweld package",
            "reinstall Runweld or restore resources/{workflow,agents,references}/",
        )
    text = path.read_text(encoding="utf-8")
    if end_before and end_before in text:
        text = text.split(end_before, 1)[0].rstrip() + "\n"
    return text


def load_stage_guide(stage: str) -> str:
    if stage not in STAGE_GUIDES:
        raise RunweldError("unknown-stage", f"no guide for stage {stage!r}", f"available: {', '.join(STAGE_GUIDES)}")
    parts = [read_guide_file(rel) for rel in STAGE_GUIDES[stage]]
    if stage == "spec":
        parts.append(SPEC_STAGE_ADDENDUM)
    return "\n\n---\n\n".join(p.strip() for p in parts) + "\n"


def load_topic_guide(topic: str) -> str:
    if topic in STAGE_GUIDES:
        return load_stage_guide(topic)
    if topic not in TOPIC_GUIDES:
        valid = sorted({*STAGE_GUIDES, *TOPIC_GUIDES})
        raise RunweldError("unknown-guide", f"unknown guide topic {topic!r}", f"available: {', '.join(valid)}")
    parts = [read_guide_file(rel) for rel in TOPIC_GUIDES[topic]]
    return "\n\n---\n\n".join(p.strip() for p in parts) + "\n"


def load_role_guide(role: str) -> str:
    if role not in ROLE_GUIDES:
        raise RunweldError("unknown-role", f"unknown role {role!r}", f"available: {', '.join(ROLE_GUIDES)}")
    guide = read_guide_file(ROLE_GUIDES[role])
    if role == "reporter":
        return guide
    return f"{guide.rstrip()}\n\n{read_guide_file('references/RUNTIME.md')}"
