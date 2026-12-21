"""Validate task-local check assignments and phase outcomes."""

from pathlib import Path, PurePosixPath
import re
from typing import Any

from runweld.core.check_scope import audit_command
from runweld.core.verification import concrete_instructions
from runweld.errors import RunweldError


def assigned_phase_checks(run: dict[str, Any], phase_n: int) -> list[str]:
    checks = run.get("checks", {}).get("phases", {}).get(str(phase_n), [])
    if not checks:
        raise RunweldError("missing-phase-binding", f"Phase {phase_n} has no assigned local checks")
    return checks


def phase_report_problems(
    phase_n: int, assigned: list[str], recorded: dict[str, str],
) -> list[str]:
    problems = [
        f"Phase {phase_n} report has an unassigned check: {cmd}"
        for cmd in recorded if cmd not in assigned
    ]
    for cmd in assigned:
        outcome = recorded.get(cmd)
        if not outcome:
            problems.append(f"Phase {phase_n} report missing phase check outcome: {cmd}")
        elif outcome.lower() != "passed":
            problems.append(f"Phase {phase_n} check {cmd!r} did not pass ({outcome})")
    return problems


def phase_binding_problems(
    root: Path, run: dict[str, Any], phases: list[dict[str, Any]],
    inherited_checks: dict[str, Any],
) -> list[str]:
    checks = run.get("checks", {})
    bindings = checks.get("phases", {})
    rationales = checks.get("rationale", {})
    by_number = {ph["n"]: ph for ph in phases}
    numbers = {str(n) for n in by_number}
    problems = [
        f"[checks.{name}] has an entry for unknown Phase {n}"
        for name, entries in (("phases", bindings), ("rationale", rationales))
        for n in entries if n not in numbers
    ]
    review_commands = {
        cmd for config in (checks, inherited_checks) for key in ("full", "required") for cmd in config.get(key, [])
    }
    audits = {cmd: audit_command(root, cmd) for cmd in review_commands}
    unbounded_sources = {
        item["source"].rsplit(" → ", 1)[-1]
        for item in audits.values() if item["scope"] == "unknown" and item["source"] != "command"
    }
    for n, phase in by_number.items():
        rationale = rationales.get(str(n), "")
        if str(n) in rationales and not concrete_instructions(rationale):
            problems.append(f'[checks.rationale]."{n}" needs a concrete scope explanation')
        if not (commands := bindings.get(str(n))):
            problems.append(
                f'Phase {n} needs an explicit local check in [checks.phases]."{n}"; '
                "write an alternate local test if a project check cannot be narrowed"
            )
            continue
        if len(set(commands)) != len(commands):
            problems.append(f"Phase {n} has duplicate check commands")
        own = [PurePosixPath(path) for path in phase["territory"]]
        waits = set()
        pending = list(phase["waits"])
        while pending:
            dep = pending.pop()
            if dep not in waits:
                waits.add(dep)
                pending.extend(by_number[dep]["waits"])
        siblings = [
            PurePosixPath(path)
            for sibling, other in by_number.items()
            if sibling != n and sibling not in waits
            for path in other["territory"]
            if PurePosixPath(path) not in own
        ]
        for cmd in commands:
            if cmd not in audits:
                audits[cmd] = audit_command(root, cmd)
            audit = audits[cmd]
            prefix = f"Phase {n} check {cmd!r}"
            unknown = audit["scope"] == "unknown"
            if audit.get("no_op"):
                problems.append(f"{prefix} does not verify anything; assign a local test")
                continue
            if audit["scope"] == "global":
                problems.append(f"{prefix} runs a global check; assign a narrower or alternate local test")
                continue
            if unknown and (cmd in review_commands or audit["source"].rsplit(" → ", 1)[-1] in unbounded_sources):
                problems.append(f"{prefix} has unbounded Review scope; assign a narrower or alternate local test")
                continue
            if unknown and not rationale.strip():
                problems.append(f'{prefix} needs a local scope explanation in [checks.rationale]."{n}"')
            for value in audit.get("targets", []):
                target = PurePosixPath(value)
                if any(target.is_relative_to(path) for path in own):
                    continue
                if any(target.is_relative_to(path) or path.is_relative_to(target) for path in siblings):
                    problems.append(f"{prefix} targets {value!r} in another phase's territory without waiting for it")
                elif any(path.is_relative_to(target) for path in own):
                    problems.append(f"{prefix} targets {value!r}, which is broader than its territory")
                elif not re.search(rf"(?<![\w./-]){re.escape(value)}(?![\w./-])", rationale):
                    problems.append(f'{prefix} targets {value!r} outside its territory; explain the explicit dependency in [checks.rationale]."{n}"')
    return problems
