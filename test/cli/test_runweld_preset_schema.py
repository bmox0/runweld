from __future__ import annotations

from pathlib import Path
import tempfile
import tomllib
import unittest

from runweld.core.models import FactoryRef, ProjectRef
from runweld.core.schema import resolve_role_executor, task_tier_assignments, validate_run_executors
from runweld.errors import RunweldError
from runweld.factory.config import (
    load_effective_project_config,
    read_factory_config,
    resolve_profile_executors,
    write_factory_config,
    write_project_file,
)
from runweld.state.store import effective_task_run, read_task_run_toml, write_task_run_toml


def expect_error(call, code):
    try:
        call()
    except RunweldError as exc:
        assert exc.code == code, exc
    else:
        raise AssertionError(f"expected {code}")


class PresetSchemaTest(unittest.TestCase):
    def test_preset_selection_round_trips_with_both_providers(self) -> None:  # run#executor-profiles-and-roles
        pair = {
            "primary": {"provider": "codex", "model": "astra", "effort": "high"},
            "secondary": {"provider": "claude", "model": "sol", "effort": "low"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            factory = FactoryRef("work", root)
            project = ProjectRef(1, factory, "app", root)
            write_factory_config(factory, {"name": "work", "profiles": {"mixed": pair}})
            raw = tomllib.loads(factory.config_path.read_text())
            assert raw.get("profiles", {}).get("mixed") == pair, "both factory preset tiers must round-trip"
            factory_config = read_factory_config(factory)
            assert resolve_profile_executors(factory_config, None) == (None, {})
            assert resolve_profile_executors(factory_config, "mixed") == ("mixed", pair)

            exceptions = {"reviewer": {"model": "review", "effort": False}}
            write_project_file(project, {
                "slug": "app",
                "profile": "mixed",
                "executors": exceptions,
                "checks": {"phase": ["scripts/check"]},
                "runtime": {"workspace": "branch", "e2e": "scripts/e2e"},
                "finish": {"target": "trunk"},
            })
            config = load_effective_project_config(project)
            assert config["profile"] == "mixed"
            assert config["tiers"] == pair
            assert config["executors"] == exceptions
            write_task_run_toml(root, config)
            run, _ = read_task_run_toml(root)
            assert run["profile"] == "mixed"
            assert run["tiers"] == pair
            assert run["executors"] == exceptions
            assert run["checks"]["phase"] == ["scripts/check"]
            assert run["runtime"]["workspace"] == "branch"
            assert run["runtime"]["e2e"] == "scripts/e2e"
            assert run["finish"]["target"] == "trunk"
            assert not validate_run_executors(run)
            assert resolve_role_executor(run, "planner") == pair["primary"]
            assert resolve_role_executor(run, "reporter") == pair["secondary"]
            assignments = task_tier_assignments(run)
            assert len(assignments) == 10
            assert [(a["scope"], a["provider"], a["model"], a["override"], a.get("effort"))
                    for a in assignments if a["role"] == "reviewer"] == [
                ("full", "codex", "review", True, None),
                ("delta", "claude", "review", True, None),
            ]

            one_off = {**pair, "secondary": {"provider": "gemini", "model": "flash"}}
            override = load_effective_project_config(project, tier_models=one_off)
            assert "profile" not in override
            assert override["tiers"] == one_off
            for role in ("scout", "prototyper", "implementer", "verifier", "lander", "reporter"):
                assert resolve_role_executor(override, role) == one_off["secondary"]
            assert resolve_role_executor(override, "judge") == pair["primary"]
            assert load_effective_project_config(project)["profile"] == "mixed"

            existing = factory.config_path.read_bytes()
            expect_error(
                lambda: write_factory_config(factory, {"name": "work", "profiles": {"mixed": {"primary": pair["primary"]}}}),
                "bad-profile-config",
            )
            assert factory.config_path.read_bytes() == existing

    def test_pending_draft_round_trips_without_resolving_roles(self) -> None:  # run#executor-selection
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            factory = FactoryRef("work", root)
            project = ProjectRef(1, factory, "app", root)
            write_factory_config(factory, {"name": "work", "profiles": {
                "codex": {"primary": {"provider": "codex", "model": "astra"},
                          "secondary": {"provider": "codex", "model": "sol"}},
            }})
            write_project_file(project, {"slug": "app", "executors": {"planner": {"provider": "codex", "model": "plan"}}})
            draft = load_effective_project_config(project)
            assert "tiers" not in draft and "profile" not in draft
            assert not validate_run_executors(draft, allow_pending=True)
            assert validate_run_executors(draft)
            assert validate_run_executors({**draft, "profile": "codex"}, allow_pending=True)
            write_task_run_toml(root, draft)
            run, _ = read_task_run_toml(root)
            assert "tiers" not in run and "profile" not in run
            assert run["executors"] == draft["executors"]
            assert resolve_role_executor(run, "planner") == {}
            assert task_tier_assignments(run) == []
            expect_error(
                lambda: effective_task_run(root, {"id": "old", "status": "active", "plan": {"approved": True}, "run": run}),
                "bad-run-config",
            )

    def test_invalid_executor_shapes_leave_existing_toml_intact(self) -> None:  # run#executor-profiles-and-roles
        pair = {
            "primary": {"provider": "codex", "model": "astra"},
            "secondary": {"provider": "claude", "model": "sol"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            factory = FactoryRef("work", root)
            project = ProjectRef(1, factory, "app", root)
            write_factory_config(factory, {"name": "work"})
            write_project_file(project, {"slug": "app"})
            write_task_run_toml(root, {"tiers": pair})
            original_run = (root / "run.toml").read_bytes()
            for old_run in (
                {"executors": {"default": pair["primary"]}},
                {"executors": {"primary": pair["primary"], "secondary": pair["secondary"]}},
                {"tiers": {"provider": "codex", "primary": "astra", "secondary": "sol"}},
                {"tiers": {**pair, "secondary": {"provider": "claude"}}},
                {"tiers": pair, "executors": {"reviewer": {"provider": "codex"}}},
            ):
                expect_error(lambda old_run=old_run: write_task_run_toml(root, old_run), "bad-run-config")
                assert (root / "run.toml").read_bytes() == original_run
                expect_error(
                    lambda old_run=old_run: read_task_run_toml(root / "missing", fallback={**old_run, "finish": {}}),
                    "bad-run-config",
                )
            for flat_factory in ('default_profile = "codex"\n', '[executors.default]\nprovider = "codex"\n'):
                factory.config_path.write_text(flat_factory)
                expect_error(lambda: read_factory_config(factory), "bad-factory-config")
            original_project = project.config_path.read_bytes()
            expect_error(
                lambda: write_project_file(project, {"slug": "app", "executors": {"default": pair["primary"]}}),
                "bad-project-config",
            )
            assert project.config_path.read_bytes() == original_project


if __name__ == "__main__":
    unittest.main()
