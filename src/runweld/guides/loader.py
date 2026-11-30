"""Verbatim DevSkills 5.0.2 guide & role loader with clean v8 CLI command mapping."""

from __future__ import annotations

from pathlib import Path

from runweld.errors import RunweldError

# Map stage/guide/role names to canonical DevSkills 5.0.2 relative files
STAGE_GUIDES: dict[str, tuple[str, ...]] = {
    "grill": ("skills/grill/SKILL.md", "skills/grill/references/INTERVIEW.md"),
    "grill-bug": ("skills/bug/SKILL.md",),
    "prototype": ("skills/prototype/SKILL.md",),
    "spec": ("skills/spec/SKILL.md", "skills/spec/references/FORMAT.md"),
    "plan": ("skills/plan/SKILL.md", "skills/plan/references/environment-contract.md"),
    "build": ("skills/build/SKILL.md",),
    "review": ("skills/review/SKILL.md", "skills/review/references/CRITERIA.md", "skills/build/references/gate.md"),
    "judge": ("agents/judge.md", "skills/build/references/judge.md", "skills/land/SKILL.md"),
    "human-gate": ("skills/build/references/rounds.md",),
    "finish": ("skills/finish/SKILL.md",),
}

TOPIC_GUIDES: dict[str, tuple[str, ...]] = {
    "tdd": ("skills/tdd/SKILL.md",),
    "epic": ("skills/epic/SKILL.md",),
    "domain-modeling": ("skills/domain-modeling/SKILL.md",),
    "commit-work": ("skills/commit-work/SKILL.md", "skills/commit-work/references/commit-message-template.md"),
    "retro": ("skills/retro/SKILL.md",),
    "verify": ("skills/verify/SKILL.md",),
    "browser-test": ("skills/browser-test/SKILL.md",),
    "handoff": ("skills/handoff/SKILL.md",),
    "writing-skills": ("skills/writing-skills/SKILL.md",),
    "vocabulary": ("references/VOCABULARY.md",),
    "codex": ("references/CODEX.md",),
}

ROLE_GUIDES: dict[str, str] = {
    "implementer": "agents/implementer.md",
    "reviewer": "agents/reviewer.md",
    "judge": "agents/judge.md",
}

V8_SPEC_ADDENDUM = """
---
### Runweld v8 Stage Contract (`spec` before `plan`)
In Runweld v8, specification is its own stage **before** planning (OpenSpec-style):
- `spec.md` defines **what & why** (product rules, invariants, Done scenarios).
- `plan.md` defines **how** to implement the approved spec (phases, territories, checks).
Commands:
  runweld spec start [TASK_ID]
  runweld spec check [TASK_ID]
  runweld spec approve [TASK_ID] --by "<Human>" --words "<approval>"
  runweld spec approve [TASK_ID] --none --reason "<why no rules change>" --by "<Human>" --words "<approval>"
""".strip()


def package_repo_root() -> Path:
    # src/runweld/guides/loader.py -> repo root is 3 levels up (or installed release root)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "docs" / "devskills" / "5.0.2").is_dir():
            return parent
        if (parent / "assets" / "devskills" / "5.0.2").is_dir():
            return parent
    return here.parents[3]


def devskills_root() -> Path:
    root = package_repo_root()
    for candidate in (root / "assets" / "devskills" / "5.0.2", root / "docs" / "devskills" / "5.0.2"):
        if candidate.is_dir():
            return candidate
    raise RunweldError(
        "missing-assets",
        "pinned DevSkills 5.0.2 assets directory not found",
        "reinstall Runweld or restore docs/devskills/5.0.2/",
    )


def browser_tab_script() -> Path:
    root = package_repo_root()
    for candidate in (
        root / "assets" / "browser-test" / "tab.mjs",
        root / "docs" / "devskills" / "5.0.2" / "skills" / "browser-test" / "tab.mjs",
        root / "workflow" / "browser-test" / "tab.mjs",
    ):
        if candidate.is_file():
            return candidate
    raise RunweldError("missing-browser-tool", "tab.mjs browser helper not found")


def read_devskills_file(rel: str, *, end_before: str | None = None) -> str:
    path = devskills_root() / rel
    if not path.is_file():
        raise RunweldError("missing-guide", f"guide file {rel!r} not found in DevSkills 5.0.2 bundle")
    text = path.read_text(encoding="utf-8")
    if end_before and end_before in text:
        text = text.split(end_before, 1)[0].rstrip() + "\n"
    return text


def load_stage_guide(stage: str) -> str:
    if stage not in STAGE_GUIDES:
        raise RunweldError("unknown-stage", f"no guide for stage {stage!r}", f"available: {', '.join(STAGE_GUIDES)}")
    parts = [read_devskills_file(rel) for rel in STAGE_GUIDES[stage]]
    if stage == "spec":
        parts.append(V8_SPEC_ADDENDUM)
    return "\n\n---\n\n".join(p.strip() for p in parts) + "\n"


def load_topic_guide(topic: str) -> str:
    if topic in STAGE_GUIDES:
        return load_stage_guide(topic)
    if topic not in TOPIC_GUIDES:
        valid = sorted({*STAGE_GUIDES, *TOPIC_GUIDES})
        raise RunweldError("unknown-guide", f"unknown guide topic {topic!r}", f"available: {', '.join(valid)}")
    parts = [read_devskills_file(rel) for rel in TOPIC_GUIDES[topic]]
    return "\n\n---\n\n".join(p.strip() for p in parts) + "\n"


def load_role_guide(role: str) -> str:
    if role not in ROLE_GUIDES:
        raise RunweldError("unknown-role", f"unknown role {role!r}", f"available: {', '.join(ROLE_GUIDES)}")
    return read_devskills_file(ROLE_GUIDES[role])
