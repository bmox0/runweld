"""Unit tests for CLI lazy startup imports and temporary bytecode caching."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_RUNWELD = REPO_ROOT / "bin" / "runweld"
SCRIPTS_TEST = REPO_ROOT / "scripts" / "test"


class CliStartupAndTestRunnerTests(unittest.TestCase):
    def test_bin_runweld_version_bytecode_policy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-checkout-") as checkout_tmp:
            checkout = Path(checkout_tmp)
            (checkout / "bin").mkdir()
            shutil.copy2(BIN_RUNWELD, checkout / "bin" / "runweld")
            shutil.copy2(REPO_ROOT / "VERSION", checkout / "VERSION")
            shutil.copytree(
                REPO_ROOT / "src",
                checkout / "src",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            bin_path = checkout / "bin" / "runweld"

            # 1. Without PYTHONPYCACHEPREFIX: no __pycache__ created in checkout.
            env_no_cache = os.environ.copy()
            env_no_cache.pop("PYTHONPYCACHEPREFIX", None)
            proc = subprocess.run(
                [str(bin_path), "--version"],
                cwd=checkout,
                env=env_no_cache,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("runweld "), proc.stdout)
            self.assertEqual(
                list((checkout / "src").rglob("__pycache__")),
                [],
                "bin/runweld --version without PYTHONPYCACHEPREFIX must not write __pycache__ in repo",
            )

            # 2. With PYTHONPYCACHEPREFIX: writes .pyc only under PYTHONPYCACHEPREFIX, none in checkout.
            with tempfile.TemporaryDirectory(prefix="runweld-test-pyc-") as cache_dir:
                env_with_cache = os.environ.copy()
                env_with_cache["PYTHONPYCACHEPREFIX"] = cache_dir
                proc_cached = subprocess.run(
                    [str(bin_path), "--version"],
                    cwd=checkout,
                    env=env_with_cache,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc_cached.returncode, 0, proc_cached.stderr)
                self.assertEqual(proc_cached.stdout, proc.stdout)
                pyc_files = list(Path(cache_dir).rglob("*.pyc"))
                self.assertTrue(
                    pyc_files,
                    "bin/runweld --version with PYTHONPYCACHEPREFIX should write .pyc into cache dir",
                )
                self.assertEqual(
                    list((checkout / "src").rglob("__pycache__")),
                    [],
                    "bin/runweld --version with PYTHONPYCACHEPREFIX must not write __pycache__ in repo",
                )

    def test_parser_and_main_do_not_eagerly_import_heavy_modules(self) -> None:
        probe = (
            "import json, sys\n"
            "import runweld.cli.main\n"
            "from runweld.cli.parser import build_parser\n"
            "parser = build_parser()\n"
            "assert 'help' in parser.subcommand_map\n"
            "assert 'finish' in parser.subcommand_map\n"
            "loaded = sorted(m for m in sys.modules if m.startswith('runweld.'))\n"
            "print(json.dumps(loaded))\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        loaded = set(importlib.import_module("json").loads(proc.stdout))
        for forbidden in (
            "runweld.ui.server",
            "runweld.engine.supervisor",
            "runweld.engine.runner",
            "runweld.state.db",
            "runweld.cli.commands.base",
            "runweld.cli.commands.runtime_ops",
            "runweld.workflow.build",
            "runweld.workflow.review",
            "runweld.workflow.judge",
        ):
            self.assertNotIn(
                forbidden,
                loaded,
                f"importing runweld.cli.parser / build_parser() must not eagerly import {forbidden}",
            )

    def test_all_lazy_parser_handlers_resolve_to_callables(self) -> None:
        from runweld.cli.parser import build_parser

        parser = build_parser()
        targets: set[tuple[str, str]] = set()

        def _walk(node: object) -> None:
            get_default = getattr(node, "get_default", None)
            if callable(get_default):
                handler = get_default("handler")
                lazy_target = getattr(handler, "_lazy_target", None)
                if lazy_target is not None:
                    targets.add(lazy_target)
            submap = getattr(node, "subcommand_map", None) or {}
            for child in submap.values():
                _walk(child)

        _walk(parser)
        self.assertGreater(len(targets), 50)
        for mod_name, attr_name in sorted(targets):
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, attr_name, None)
            self.assertTrue(callable(fn), f"{mod_name}.{attr_name} is not callable")

    def test_scripts_test_uses_temp_pycache_without_repo_artifacts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-runner-fixture-") as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "src" / "samplepkg").mkdir(parents=True)
            (root / "test" / "unit").mkdir(parents=True)
            shutil.copy2(SCRIPTS_TEST, root / "scripts" / "test")
            (root / "src" / "samplepkg" / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
            (root / "test" / "unit" / "test_sample.py").write_text(
                "import os, sys, unittest\n"
                "from pathlib import Path\n"
                "import samplepkg\n"
                "class SampleTests(unittest.TestCase):\n"
                "    def test_pycache_prefix(self):\n"
                "        prefix = os.environ.get('PYTHONPYCACHEPREFIX', '')\n"
                "        self.assertTrue(prefix, 'scripts/test must set PYTHONPYCACHEPREFIX')\n"
                "        self.assertEqual(sys.pycache_prefix, prefix)\n"
                "        self.assertFalse(sys.dont_write_bytecode)\n"
                "        self.assertEqual(samplepkg.VALUE, 42)\n"
                "        self.assertTrue(list(Path(prefix).rglob('*.pyc')))\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env.pop("PYTHONPYCACHEPREFIX", None)
            proc = subprocess.run(
                [str(root / "scripts" / "test"), "test/unit/test_sample.py"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                list(root.rglob("__pycache__")),
                [],
                "scripts/test must leave zero __pycache__ directories inside the repository",
            )


if __name__ == "__main__":
    unittest.main()
