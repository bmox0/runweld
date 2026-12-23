"""Enforce strictly acyclic layered architecture in src/runweld/ (ADR 0004)."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]

# Strict layer dependency allowlist (ADR 0004): every edge must point downward.
ALLOWED: dict[str, set[str]] = {
    # Layer 0: Core
    "errors": set(),
    "core": {"errors"},
    # Layer 1: Infrastructure
    "guides": {"errors"},
    "prompts": {"errors", "guides"},
    "runners": {"errors", "core"},
    "git_ops": {"errors", "core"},
    "factory": {"errors", "core", "git_ops"},
    "spec": {"errors", "core", "git_ops"},
    "state": {"(root)", "errors", "core", "git_ops"},
    # Layer 2: Workflow domain & in-process stage dispatch
    "workflow": {"errors", "core", "guides", "prompts", "git_ops", "factory", "state", "spec"},
    # Layer 3: Autonomous engine runtime
    "engine": {"errors", "core", "guides", "prompts", "runners", "git_ops", "factory", "state", "spec", "workflow"},
    # Layer 4: Top-level interfaces
    "ui": {"(root)", "errors", "core", "guides", "runners", "git_ops", "factory", "state", "spec", "workflow", "engine"},
    "cli": {"(root)", "errors", "core", "guides", "prompts", "runners", "git_ops", "factory", "state", "spec", "workflow", "engine", "ui"},
    # Package root (__init__.py)
    "(root)": set(),
}


def pkg_of(rel: Path) -> str:
    if len(rel.parts) == 1:
        stem = rel.stem
        if stem in ("errors", "prompts"):
            return stem
        return "(root)"
    return rel.parts[0]


def target_pkg(module: str) -> str:
    parts = module.split(".")
    if len(parts) < 2:
        return "(root)"
    sub = parts[1]
    if sub in ("errors", "prompts"):
        return sub
    return sub


class TestArchitectureLayers(unittest.TestCase):
    def test_acyclic_layered_architecture_and_no_workflow_prints(self) -> None:
        src = REPO_ROOT / "src" / "runweld"

        graph: dict[str, set[str]] = defaultdict(set)
        violations: list[str] = []

        for py_file in sorted(src.rglob("*.py")):
            rel = py_file.relative_to(src)
            src_pkg = pkg_of(rel)
            assert src_pkg in ALLOWED, f"unregistered top-level package {src_pkg!r} ({rel}); update ADR 0004 and ALLOWED"
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("runweld"):
                    modules.append(node.module)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "runweld" or alias.name.startswith("runweld."):
                            modules.append(alias.name)
                for mod in modules:
                    dst_pkg = target_pkg(mod)
                    if dst_pkg == src_pkg:
                        continue
                    graph[src_pkg].add(dst_pkg)
                    if dst_pkg not in ALLOWED[src_pkg]:
                        violations.append(
                            f"{rel}:{node.lineno}: forbidden cross-layer import `{src_pkg}` -> `{dst_pkg}` ({mod})"
                        )

        # Verify zero cross-package cycles of any length via DFS.
        cycles: list[list[str]] = []
        color: dict[str, int] = {}
        stack: list[str] = []

        def dfs(node: str) -> None:
            color[node] = 1
            stack.append(node)
            for nxt in sorted(graph.get(node, ())):
                c = color.get(nxt, 0)
                if c == 1:
                    idx = stack.index(nxt)
                    cycles.append([*stack[idx:], nxt])
                elif c == 0:
                    dfs(nxt)
            stack.pop()
            color[node] = 2

        for pkg in sorted(ALLOWED):
            if color.get(pkg, 0) == 0:
                dfs(pkg)

        # Verify zero print() calls inside Layer 2 workflow modules (CLI owns stdout).
        wf_prints: list[str] = []
        for py_file in sorted((src / "workflow").rglob("*.py")):
            rel = py_file.relative_to(src)
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                    wf_prints.append(f"{rel}:{node.lineno}: direct print() call in Layer 2 workflow module")

        errors = violations + [f"package cycle: {' -> '.join(c)}" for c in cycles] + wf_prints
        assert not errors, "\n".join(f"architecture-layers: {err}" for err in errors)


if __name__ == "__main__":
    unittest.main()
