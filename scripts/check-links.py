#!/usr/bin/env python3
"""Check the reference layer of the runweld tree.

Walks resources/workflow/, resources/agents/ and resources/references/ plus the
repository root's own *.md files (root only, not recursive), reads every .md
file, and checks three things line by line (skipping anything inside a fenced
code block):

  R1 file links      - [text](target) resolves to a file that exists
  R2 namespace        - runweld <name> names a skill under resources/workflow/ or an
                        agent under resources/agents/
  R3 retired tokens     - retired skill, agent and hook names are
                        findings unless allowlisted

and two things per file:

  BUDGET               - every .md under those resource directories has
                        exactly one line in scripts/word-budgets.txt and is
                        within it, and every line there names such a file
  FRONT                - each entry skill and agent
                        opens with a frontmatter block of `key: value` lines,
                        quotes balanced, whose name is <name> and which has a
                        description

An R3 finding is suppressed by scripts/link-allow.txt, one
`path:line:token` entry per line: suppression applies only when the named
token is the one found at that exact path and line, so a different token on
the same line — or a second retired token sharing the line with an
allowlisted one — is still reported. An allowlist entry that matches
nothing in the tree today, because the line moved, the token isn't there
anymore, or the file is gone, is itself a finding, reported as ALLOWLIST.
A malformed entry (missing the `:token` field) is refused outright: the
check prints the problem to stderr and exits 1 rather than guessing at what
was meant.

Exit code is 0 when there are no findings, 1 otherwise.
"""

import os
import re
import sys
from collections import namedtuple
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WALK_DIRS = ("resources/workflow", "resources/agents", "resources/references")
ALLOWLIST_PATH = Path(__file__).resolve().parent / "link-allow.txt"
BUDGETS_PATH = Path(__file__).resolve().parent / "word-budgets.txt"
SKILLS_DIR = REPO_ROOT / "resources" / "workflow"
AGENTS_DIR = REPO_ROOT / "resources" / "agents"

RULES = ("R1", "R2", "R3", "ALLOWLIST", "BUDGET", "FRONT")

FENCE_RE = re.compile(r"^\s*`{3,}")
LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
NAMESPACE_RE = re.compile(r"`runweld ([a-z][a-z0-9-]*)`")
RETIRED_WORDS = (
    "diagnose",
    "brainstorming",
    "test-driven-development",
    "grill-me",
    "to-plan",
    "to-implement",
    "gate-a",
    "gate-b",
    "test-writer",
    "run-state",
    "plan-check",
    "grill-with-docs",
    "review-criteria",
    "commit-guard",
    "finish-guard",
    "branch-guard",
    "builder",
    "preflight",
    "git-guard",
    "open-prototype",
    "session-start",
    "find-polluter",
    "writing-great-skills",
)
RETIRED_WORD_RE = re.compile(
    r"\b(" + "|".join(re.escape(w) for w in RETIRED_WORDS) + r")\b"
)

# path:line:token — path has no colons in this tree, line is digits, token
# is a bare word (letters, digits, hyphens). Anything else, including the
# old two-field path:line form, fails to match and is refused as malformed.
ALLOW_ENTRY_RE = re.compile(
    r"^(?P<path>[^:\s][^:]*):(?P<lineno>\d+):(?P<token>[A-Za-z0-9][A-Za-z0-9-]*)$"
)

AllowEntry = namedtuple("AllowEntry", ("path", "lineno", "token"))


class AllowlistError(Exception):
    """Raised when scripts/link-allow.txt contains a malformed entry."""


def find_md_files():
    files = []
    for entry in REPO_ROOT.glob("*.md"):
        if entry.is_file():
            files.append(entry)
    for d in WALK_DIRS:
        base = REPO_ROOT / d
        if not base.is_dir():
            continue
        for root, _dirs, names in os.walk(base):
            for name in names:
                if name.endswith(".md"):
                    files.append(Path(root) / name)
    return sorted(files)


def parse_allowlist_entry(raw, source_lineno):
    m = ALLOW_ENTRY_RE.match(raw)
    if not m:
        raise AllowlistError(
            f"link-allow.txt:{source_lineno}: malformed entry {raw!r} "
            "(expected 'path:line:token')"
        )
    return AllowEntry(m.group("path"), int(m.group("lineno")), m.group("token"))


def load_allowlist():
    entries = []
    if ALLOWLIST_PATH.exists():
        for source_lineno, raw in enumerate(
            ALLOWLIST_PATH.read_text(encoding="utf-8").splitlines(), start=1
        ):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            entries.append(parse_allowlist_entry(line, source_lineno))
    return entries


def build_allow_index(entries):
    index = {}
    for i, entry in enumerate(entries):
        index.setdefault((entry.path, entry.lineno, entry.token), []).append(i)
    return index


def iter_unfenced_lines(path):
    """Yield (lineno, line) for every line not inside a fenced code block."""
    in_fence = False
    text = path.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        yield lineno, line


def rel(path):
    return str(path.relative_to(REPO_ROOT))


def check_r1(path, lineno, line, findings):
    for m in LINK_RE.finditer(line):
        target = m.group(2).strip()
        if SCHEME_RE.match(target):
            continue
        if target.startswith("#"):
            continue
        target_path = target.split("#", 1)[0]
        resolved = (path.parent / target_path).resolve()
        if not resolved.exists():
            findings["R1"].append(
                f"{rel(path)}:{lineno}: R1 dangling link '{target}'"
            )


def check_r2(path, lineno, line, findings):
    for m in NAMESPACE_RE.finditer(line):
        name = m.group(1)
        skill_file = SKILLS_DIR / name / "GUIDE.md"
        agent_file = AGENTS_DIR / f"{name}.md"
        if name in {
            "help",
            "factory",
            "project",
            "next",
            "task",
            "profile",
            "ui",
            "run",
            "stop",
            "inbox",
            "tools",
            "skills",
            "approve",
            "skip",
            "handoff",
            "prune",
            "update",
            "clarify",
            "prototype",
            "spec",
            "plan",
            "build",
            "review",
            "judge",
            "human-gate",
            "finish",
        }:
            continue
        if not skill_file.is_file() and not agent_file.is_file():
            findings["R2"].append(
                f"{rel(path)}:{lineno}: R2 unknown skill 'runweld {name}'"
            )


def check_r3(path, lineno, line, findings, allow_index, allow_matched):
    path_key = rel(path)
    key = f"{path_key}:{lineno}"
    for match in RETIRED_WORD_RE.finditer(line):
        token = match.group(0)
        idxs = allow_index.get((path_key, lineno, token))
        if idxs:
            for i in idxs:
                allow_matched[i] = True
            continue
        findings["R3"].append(f"{key}: R3 retired token '{token}'")


def check_budgets(findings):
    budgets = {}
    if BUDGETS_PATH.exists():
        for n, raw in enumerate(BUDGETS_PATH.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) != 2 or not parts[1].isdigit():
                findings["BUDGET"].append(f"word-budgets.txt:{n}: malformed line {raw!r}")
                continue
            if parts[0] in budgets:
                findings["BUDGET"].append(f"word-budgets.txt:{n}: second line for {parts[0]}")
            budgets[parts[0]] = int(parts[1])
    seen = set()
    for d in WALK_DIRS:
        base = REPO_ROOT / d
        for path in sorted(base.rglob("*.md")) if base.is_dir() else []:
            key = rel(path)
            seen.add(key)
            words = len(path.read_text(encoding="utf-8").split())
            if key not in budgets:
                findings["BUDGET"].append(f"{key}: BUDGET no budget line ({words} words)")
            elif words > budgets[key]:
                findings["BUDGET"].append(
                    f"{key}: BUDGET {words} words, over its budget of {budgets[key]}"
                )
    for key in sorted(set(budgets) - seen):
        findings["BUDGET"].append(f"{key}: BUDGET line for a file that is not a budgeted markdown file")


FRONT_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):(?:\s+(.*))?$")


def check_frontmatter(path, expected_name, findings):
    key = rel(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---":
        findings["FRONT"].append(f"{key}: FRONT no frontmatter block")
        return
    try:
        end = lines.index("---", 1)
    except ValueError:
        findings["FRONT"].append(f"{key}: FRONT frontmatter block never closes")
        return
    fields = {}
    nested = False
    for n, line in enumerate(lines[1:end], start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if nested and line[:1] in (" ", "\t"):
            continue
        m = FRONT_LINE_RE.match(line)
        if not m:
            findings["FRONT"].append(f"{key}:{n}: FRONT not a 'key: value' line")
            continue
        value = (m.group(2) or "").strip()
        nested = value in ("", "|", ">", "|-", ">-")
        closing = {"'": "'", '"': '"', "[": "]", "{": "}"}.get(value[:1])
        if closing and (len(value) < 2 or value[-1] != closing):
            findings["FRONT"].append(f"{key}:{n}: FRONT unbalanced {value[0]}")
        elif not closing and (": " in value or value.endswith(":")):
            findings["FRONT"].append(f"{key}:{n}: FRONT a plain value cannot hold ': '; quote it")
        fields[m.group(1)] = value.strip("'\"")
    if fields.get("name") != expected_name:
        findings["FRONT"].append(f"{key}: FRONT name is {fields.get('name')!r}, expected {expected_name!r}")
    if not fields.get("description"):
        findings["FRONT"].append(f"{key}: FRONT no description")


def check_frontmatters(findings):
    for path in sorted(SKILLS_DIR.glob("*/GUIDE.md")):
        check_frontmatter(path, path.parent.name, findings)
    for path in sorted(AGENTS_DIR.glob("*.md")):
        check_frontmatter(path, path.stem, findings)


def main():
    try:
        allow_entries = load_allowlist()
    except AllowlistError as exc:
        print(exc, file=sys.stderr)
        return 1

    allow_index = build_allow_index(allow_entries)
    allow_matched = [False] * len(allow_entries)

    findings = {rule: [] for rule in RULES}

    for path in find_md_files():
        for lineno, line in iter_unfenced_lines(path):
            check_r1(path, lineno, line, findings)
            check_r2(path, lineno, line, findings)
            check_r3(path, lineno, line, findings, allow_index, allow_matched)

    check_budgets(findings)
    check_frontmatters(findings)

    for i, entry in enumerate(allow_entries):
        if not allow_matched[i]:
            findings["ALLOWLIST"].append(
                f"{entry.path}:{entry.lineno}: ALLOWLIST entry does not match "
                f"token '{entry.token}' at that location"
            )

    for rule in RULES:
        for msg in findings[rule]:
            print(msg)

    total = 0
    for rule in RULES:
        count = len(findings[rule])
        total += count
        print(f"{rule}: {count} finding{'s' if count != 1 else ''}")

    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
