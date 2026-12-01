"""Deterministic OpenSpec engine: `<task>/spec.md` -> `docs/spec/*.md` + archive."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from runweld.errors import RunweldError
from runweld.git_ops.verify import git
from runweld.state.store import atomic_write_text, sha256_text

AREA_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
RULE_ID_RE = re.compile(r"^([a-z0-9][a-z0-9-]*)#([a-z0-9][a-z0-9-]*)$")
ENTRY_RE = re.compile(r"^([+~-])\s+([a-z0-9][a-z0-9-]*)#([a-z0-9][a-z0-9-]*)\s*$")


def spec_dir(root: Path) -> Path:
    return root / "docs" / "spec"


H3_RULE_RE = re.compile(r"^###\s+([a-z0-9][a-z0-9-]*)(?:\s*[—-]\s*(.*))?$")


def parse_area_file(text: str) -> dict[str, Any]:
    """Parse a docs/spec/<area>.md file (both `## rule` and `### rule — summary` formats)."""
    lines = text.splitlines()
    title = ""
    about = ""
    rules: dict[str, dict[str, Any]] = {}
    current_rule: str | None = None
    for line in lines:
        if line.startswith("# ") and not title:
            title = line[2:].strip()
        elif line.startswith("About:") and current_rule is None:
            about = line.removeprefix("About:").strip()
        elif line.startswith("## "):
            current_rule = line[3:].strip()
            rules[current_rule] = {"body": [], "why": "", "done": []}
        elif (m3 := H3_RULE_RE.match(line)) is not None:
            current_rule = m3.group(1)
            summary = (m3.group(2) or "").strip()
            rules[current_rule] = {"body": [summary] if summary else [], "why": "", "done": []}
        elif current_rule is not None:
            if line.startswith("Why:"):
                rules[current_rule]["why"] = line.removeprefix("Why:").strip()
            elif line.startswith("Done:"):
                rules[current_rule]["done"].append(line.removeprefix("Done:").strip())
            elif line.strip() or rules[current_rule]["body"]:
                rules[current_rule]["body"].append(line)
        elif not about and line.strip() and title:
            about = line.strip()
    for r in rules.values():
        while r["body"] and not r["body"][-1].strip():
            r["body"].pop()
    return {"title": title, "about": about, "rules": rules}


def render_area_file(area: str, data: dict[str, Any]) -> str:
    title = data.get("title") or area.replace("-", " ").title()
    lines = [f"# {title}", ""]
    if data.get("about"):
        lines.append(f"About: {data['about']}")
        lines.append("")
    for rule_id, rule in data.get("rules", {}).items():
        lines.append(f"## {rule_id}")
        lines.append("")
        for b in rule.get("body", []):
            lines.append(b)
        if rule.get("why"):
            lines.append(f"Why: {rule['why']}")
        for d in rule.get("done", []):
            lines.append(f"Done: {d}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_readme(areas: dict[str, dict[str, Any]]) -> str:
    lines = ["# Product Specification", ""]
    if not areas:
        lines.append("No product rules recorded yet.")
    else:
        for area in sorted(areas):
            about = areas[area].get("about") or ""
            count = len(areas[area].get("rules", {}))
            suffix = f" — {about}" if about else ""
            lines.append(f"- [{area}]({area}.md) ({count} rule{'s' if count != 1 else ''}){suffix}")
    lines.append("")
    return "\n".join(lines)


def list_specs(root: Path) -> list[dict[str, Any]]:
    sdir = spec_dir(root)
    if not sdir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(sdir.glob("*.md")):
        if path.name == "README.md":
            continue
        area = path.stem
        parsed = parse_area_file(path.read_text(encoding="utf-8"))
        for rule_id, rule in parsed["rules"].items():
            items.append(
                {
                    "id": f"{area}#{rule_id}",
                    "area": area,
                    "rule": rule_id,
                    "about": parsed["about"],
                    "why": rule["why"],
                    "summary": (rule["body"][0] if rule["body"] else "").strip(),
                }
            )
    return items


def show_spec(root: Path, full_id: str) -> dict[str, Any]:
    m = RULE_ID_RE.match(full_id.strip())
    if not m:
        raise RunweldError("bad-spec-id", f"invalid rule id {full_id!r} (expected area#rule)", "run `runweld spec list`")
    area, rule_id = m.group(1), m.group(2)
    path = spec_dir(root) / f"{area}.md"
    if not path.is_file():
        raise RunweldError("no-rule", f"no spec rule {full_id!r}", "run `runweld spec list`")
    parsed = parse_area_file(path.read_text(encoding="utf-8"))
    if rule_id not in parsed["rules"]:
        raise RunweldError("no-rule", f"no spec rule {full_id!r}", "run `runweld spec list`")
    history: list[str] = []
    arch_dir = spec_dir(root) / "archive"
    if arch_dir.is_dir():
        for ap in sorted(arch_dir.glob("*.md")):
            txt = ap.read_text(encoding="utf-8")
            if full_id in txt:
                history.append(ap.name)
    return {
        "id": full_id,
        "area": area,
        "rule": rule_id,
        "about": parsed["about"],
        **parsed["rules"][rule_id],
        "archive": history,
    }


def load_areas_at_rev(root: Path, rev: str) -> dict[str, dict[str, Any]]:
    ls = git("ls-tree", "-r", "--name-only", rev, "docs/spec", cwd=root, check=False)
    areas: dict[str, dict[str, Any]] = {}
    if ls.returncode != 0:
        return areas
    for rel in ls.stdout.splitlines():
        rel = rel.strip()
        if not rel.startswith("docs/spec/") or not rel.endswith(".md"):
            continue
        rest = rel.removeprefix("docs/spec/")
        if "/" in rest or rest == "README.md":
            continue
        area = rest[:-3]
        content = git("show", f"{rev}:{rel}", cwd=root).stdout
        areas[area] = parse_area_file(content)
    return areas


def load_areas_on_disk(root: Path) -> dict[str, dict[str, Any]]:
    sdir = spec_dir(root)
    if not sdir.is_dir():
        return {}
    areas: dict[str, dict[str, Any]] = {}
    for path in sorted(sdir.glob("*.md")):
        if path.name == "README.md":
            continue
        areas[path.stem] = parse_area_file(path.read_text(encoding="utf-8"))
    return areas


def parse_spec_draft(text: str) -> dict[str, Any]:
    """Parse standalone OpenSpec `<task>/spec.md` draft.

    Expected structure:
      # <Title>

      ## Why
      <rationale>

      ## Spec
      none
      -- OR one or more entries:
      + area#rule
      About: <required if area is new>
      <rule description>
      Why: <why this rule exists>
      Done: <verifiable scenario>
    """
    lines = text.splitlines()
    title = ""
    sections: dict[str, list[str]] = {}
    current_sec: str | None = None
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        if not in_fence and line.startswith("## "):
            current_sec = line[3:].strip().lower()
            sections[current_sec] = []
            continue
        if current_sec is not None:
            sections[current_sec].append(line)

    problems: list[str] = []
    if not title:
        problems.append("missing `# Title` heading")
    why_lines = [l for l in sections.get("why", []) if l.strip()]
    if not why_lines:
        problems.append("missing non-empty `## Why` section explaining why this change/system exists")
    if "spec" not in sections:
        problems.append("missing `## Spec` section")
        return {"title": title, "why": "\n".join(why_lines), "none": False, "entries": [], "problems": problems}

    spec_lines = [l for l in sections["spec"]]
    nonempty = [l.strip() for l in spec_lines if l.strip()]
    if not nonempty:
        problems.append("`## Spec` is empty (write `none` or `+`/`~`/`-` entries)")
        return {"title": title, "why": "\n".join(why_lines), "none": False, "entries": [], "problems": problems}
    if len(nonempty) == 1 and nonempty[0].lower() == "none":
        return {"title": title, "why": "\n".join(why_lines), "none": True, "entries": [], "problems": problems}

    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for raw in spec_lines:
        m = ENTRY_RE.match(raw.strip())
        if m:
            cur = {
                "op": m.group(1),
                "area": m.group(2),
                "rule": m.group(3),
                "about": "",
                "why": "",
                "done": [],
                "body": [],
            }
            entries.append(cur)
            continue
        if cur is None:
            if raw.strip():
                problems.append(f"unexpected line before first `+`/`~`/`-` rule entry: {raw.strip()!r}")
            continue
        stripped = raw.strip()
        if stripped.startswith("About:"):
            cur["about"] = stripped.removeprefix("About:").strip()
        elif stripped.startswith("Why:"):
            cur["why"] = stripped.removeprefix("Why:").strip()
        elif stripped.startswith("Done:"):
            val = stripped.removeprefix("Done:").strip()
            if val:
                cur["done"].append(val)
        elif stripped or cur["body"]:
            cur["body"].append(raw)

    for e in entries:
        while e["body"] and not e["body"][-1].strip():
            e["body"].pop()
        fid = f"{e['area']}#{e['rule']}"
        if not e["why"]:
            problems.append(f"{fid}: missing non-empty `Why:` line")
        if e["op"] == "+" and not e["done"]:
            problems.append(f"{fid}: added rule (`+`) requires at least one `Done:` scenario")
        if e["op"] in ("+", "~") and not any(l.strip() for l in e["body"]):
            problems.append(f"{fid}: missing rule description")

    return {"title": title, "why": "\n".join(why_lines), "none": False, "entries": entries, "problems": problems}


def check_spec_draft(tree: Path, spec_file: Path, base: str) -> dict[str, Any]:
    if not spec_file.is_file():
        raise RunweldError(
            "no-spec-draft",
            f"spec draft {spec_file} does not exist",
            "run `runweld spec start` and write the specification",
        )
    text = spec_file.read_text(encoding="utf-8")
    parsed = parse_spec_draft(text)
    problems = list(parsed["problems"])

    base_areas = load_areas_at_rev(tree, base)
    # Apply entries onto a copy of base_areas to validate consistency
    working: dict[str, dict[str, Any]] = {
        a: {"title": d["title"], "about": d["about"], "rules": dict(d["rules"])}
        for a, d in base_areas.items()
    }
    for e in parsed["entries"]:
        area, rule, op = e["area"], e["rule"], e["op"]
        fid = f"{area}#{rule}"
        if op == "+":
            if area not in working:
                if not e["about"]:
                    problems.append(f"{fid}: new area `{area}` requires an `About:` line")
                working[area] = {"title": area.replace("-", " ").title(), "about": e["about"], "rules": {}}
            elif rule in working[area]["rules"]:
                problems.append(f"{fid}: rule already exists (use `~` to modify)")
                continue
            working[area]["rules"][rule] = {"body": e["body"], "why": e["why"], "done": e["done"]}
        elif op == "~":
            if area not in working or rule not in working[area]["rules"]:
                problems.append(f"{fid}: cannot modify missing rule (use `+` to add)")
                continue
            prev_done = working[area]["rules"][rule].get("done", [])
            working[area]["rules"][rule] = {
                "body": e["body"],
                "why": e["why"],
                "done": e["done"] or prev_done,
            }
        elif op == "-":
            if area not in working or rule not in working[area]["rules"]:
                problems.append(f"{fid}: cannot remove missing rule")
                continue
            del working[area]["rules"][rule]
            if not working[area]["rules"]:
                del working[area]

    if problems:
        raise RunweldError(
            "bad-spec",
            "spec check failed:\n  - " + "\n  - ".join(problems),
            f"fix {spec_file} and rerun `runweld spec check`",
        )
    return {
        "digest": sha256_text(text),
        "title": parsed["title"],
        "none": parsed["none"],
        "entry_count": len(parsed["entries"]),
        "touched_areas": sorted({e["area"] for e in parsed["entries"]}),
        "areas": working,
        "raw_text": text,
    }


def verify_approved_spec_digest(st: dict[str, Any], spec_file: Path) -> str:
    approved = st["spec"].get("approved")
    if not approved or not approved.get("digest"):
        raise RunweldError(
            "spec-unapproved",
            "spec has not been approved",
            f"run `runweld spec approve {st['id']}`",
        )
    if not spec_file.is_file():
        raise RunweldError(
            "no-spec-draft",
            f"approved spec file {spec_file} is missing",
            "restore spec.md before continuing",
        )
    cur_digest = sha256_text(spec_file.read_text(encoding="utf-8"))
    if cur_digest != approved["digest"]:
        raise RunweldError(
            "spec-drifted",
            f"spec.md changed after approval (approved {approved['digest'][:12]}, current {cur_digest[:12]})",
            f"restore the approved spec.md or re-approve via `runweld spec approve {st['id']}`",
        )
    return cur_digest


def apply_spec_draft(tree: Path, spec_file: Path, base: str, folder: str) -> dict[str, Any]:
    checked = check_spec_draft(tree, spec_file, base)
    if checked["none"]:
        return {"applied": False, "none": True, "files": []}

    sdir = spec_dir(tree)
    sdir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    target_areas = checked["areas"]
    touched = set(checked["touched_areas"])
    # Only write/delete areas actually touched by this spec draft (never overwrite untouched areas!)
    for area in sorted(touched):
        p = sdir / f"{area}.md"
        if area not in target_areas:
            p.unlink(missing_ok=True)
            written.append(f"docs/spec/{area}.md (deleted)")
        else:
            atomic_write_text(p, render_area_file(area, target_areas[area]))
            written.append(f"docs/spec/{area}.md")

    readme = sdir / "README.md"
    atomic_write_text(readme, render_readme(target_areas))
    written.append("docs/spec/README.md")

    arch = sdir / "archive" / f"{folder}.md"
    atomic_write_text(arch, checked["raw_text"].rstrip() + "\n")
    written.append(f"docs/spec/archive/{folder}.md")

    return {"applied": True, "none": False, "files": written, "digest": checked["digest"]}


SPEC_DRAFT_TEMPLATE = """# {title}

## Why
Explain *why* this change or behavior exists in the system (problem, invariant, user impact).

## Spec
<!-- Write `none` if no product rules change, or add `+` / `~` / `-` entries: -->
+ example-area#rule-name
About: Short description of a new spec area (only needed if area is new)
Describe the required system behavior clearly and concretely.
Why: Why this invariant must hold.
Done: Observable end-to-end scenario proving the rule works.
"""
