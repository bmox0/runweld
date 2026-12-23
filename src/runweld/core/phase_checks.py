"""Validate task-local check assignments and phase outcomes."""

from pathlib import Path, PurePosixPath
from typing import Any

from runweld.core.check_scope import audit_command


def assigned_phase_checks(run: dict[str, Any], phase_n: int) -> list[str]:
    return list(((run.get("checks") or {}).get("phases") or {}).get(str(phase_n)) or [])


def _unwaited_sibling_territories(
    phases: list[dict[str, Any]],
    phase_n: int,
    *,
    phase: dict[str, Any] | None = None,
) -> tuple[list[PurePosixPath], list[PurePosixPath]]:
    by_number = {ph["n"]: ph for ph in phases}
    target_phase = phase if phase is not None else by_number.get(phase_n)
    if target_phase is None:
        return [], []
    own = [
        PurePosixPath(path)
        for path in [*(target_phase.get("territory") or []), *(target_phase.get("grants") or [])]
    ]
    waits: set[int] = set()
    pending = list(target_phase.get("waits") or [])
    while pending:
        dep = pending.pop()
        if dep not in waits:
            waits.add(dep)
            if dep in by_number:
                pending.extend(by_number[dep].get("waits") or [])
    siblings = [
        PurePosixPath(path)
        for sibling, other in by_number.items()
        if sibling != phase_n and sibling not in waits
        for path in (other.get("territory") or [])
        if PurePosixPath(path) not in own
    ]
    return own, siblings


def phase_report_problems(
    phase_n: int,
    assigned: list[str],
    recorded: dict[str, str],
    *,
    root: Path | None = None,
    phases: list[dict[str, Any]] | None = None,
    phase: dict[str, Any] | None = None,
) -> list[str]:
    del assigned
    if not recorded:
        return [f"Phase {phase_n} report requires at least one passing local check"]
    own, siblings = (
        _unwaited_sibling_territories(phases, phase_n, phase=phase)
        if root is not None and phases is not None
        else ([], [])
    )
    problems: list[str] = []
    for cmd, outcome in recorded.items():
        if not outcome or outcome.strip().lower() != "passed":
            problems.append(f"Phase {phase_n} check {cmd!r} did not pass ({outcome or 'missing'})")
        if root is not None:
            audit = audit_command(root, cmd)
            if audit.get("no_op"):
                problems.append(f"Phase {phase_n} check {cmd!r} does not verify anything; run a real local check")
                continue
            if phases is not None:
                for value in audit.get("targets", []):
                    target = PurePosixPath(value)
                    if any(target.is_relative_to(path) for path in own):
                        continue
                    if any(target.is_relative_to(sib) or sib.is_relative_to(target) for sib in siblings):
                        problems.append(
                            f"Phase {phase_n} check {cmd!r} targets {value!r} in another phase's territory without waiting for it"
                        )
    return problems


def phase_binding_problems(
    root: Path, run: dict[str, Any], phases: list[dict[str, Any]],
    inherited_checks: dict[str, Any],
) -> list[str]:
    checks = run.get("checks") or {}
    bindings = checks.get("phases") or {}
    rationales = checks.get("rationale") or {}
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
    for n in by_number:
        if not (commands := bindings.get(str(n))):
            continue
        if len(set(commands)) != len(commands):
            problems.append(f"Phase {n} has duplicate check commands")
        own, siblings = _unwaited_sibling_territories(phases, n)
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
            for value in audit.get("targets", []):
                target = PurePosixPath(value)
                if any(target.is_relative_to(path) for path in own):
                    continue
                if any(target.is_relative_to(path) or path.is_relative_to(target) for path in siblings):
                    problems.append(f"{prefix} targets {value!r} in another phase's territory without waiting for it")
                elif any(path.is_relative_to(target) for path in own):
                    problems.append(f"{prefix} targets {value!r}, which is broader than its territory")
    return problems
