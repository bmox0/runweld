"""Dependency checks shared by phase snapshot exporters and validators."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Any


def phase_dependencies(
    phases: Any, *, id_key: str = "id", path: str = "phases"
) -> tuple[dict[int, list[int]] | None, str | None]:
    """Return direct dependencies in source order, or a diagnostic for an unavailable graph."""
    if not isinstance(phases, list) or not phases:
        return None, f"{path}: must be a non-empty list"

    dependencies: dict[int, list[int]] = {}
    for index, phase in enumerate(phases):
        row_path = f"{path}[{index}]"
        if not isinstance(phase, dict):
            return None, f"{row_path}: must be an object"
        phase_id = phase.get(id_key)
        if type(phase_id) is not int or phase_id < 1:
            return None, f"{row_path}.{id_key}: must be a positive integer"
        if phase_id in dependencies:
            return None, f"{row_path}.{id_key}: duplicate phase ID {phase_id}"
        waits = phase.get("waits")
        if not isinstance(waits, list) or any(type(dep) is not int or dep < 1 for dep in waits):
            return None, f"{row_path}.waits: must be an explicit list of positive integer phase IDs"
        if len(set(waits)) != len(waits):
            return None, f"{row_path}.waits: contains duplicate phase IDs"
        if phase_id in waits:
            return None, f"{row_path}.waits: phase cannot wait for itself"
        dependencies[phase_id] = waits.copy()

    for index, waits in enumerate(dependencies.values()):
        for dep in waits:
            if dep not in dependencies:
                return None, f"{path}[{index}].waits: unknown prerequisite phase ID {dep}"
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError:
        return None, f"{path}: waits must form an acyclic graph"
    return dependencies, None
