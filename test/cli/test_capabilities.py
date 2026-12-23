"""Tests for project capabilities, check scope auditing, and task run.toml contract checks."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from runweld.core.check_scope import audit_command
from runweld.errors import RunweldError
from runweld.state.store import load_state, read_task_run_toml, resolve_task_ref, write_task_run_toml
from cli_helpers import git_run, init_state_env, make_repo, run_cli


class TestRunweldCapabilities(unittest.TestCase):
    def test_capabilities_check_audit_and_run_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state_dir = init_state_env(root)
            repo = make_repo(root)

            def cli(*args, cwd=repo, check=True):
                return run_cli(list(args), cwd=cwd, state_dir=state_dir, check=check)

            def view(*args, cwd=repo):
                return json.loads(cli(*args, "--json", cwd=cwd).stdout)

            view("factory", "init", "fixture")
            recipe = "Start the simulator. Apply the test migrations using ${TEST_DATABASE_URL}."
            preview = cli(
                "project", "onboard", "--factory", "fixture", "--check",
                "--capability", f"mobile DB={recipe}", "--json", check=False,
            )
            assert preview.returncode == 0, "read-only onboarding should accept a named capability"
            checkout = repo / "apps/web"
            checkout.mkdir(parents=True)
            (checkout / "src").mkdir()
            (repo / "scripts").mkdir(exist_ok=True)
            (repo / "scripts/check").write_text("#!/bin/sh\nnpm run lint\ncd apps/web && npm run typecheck:all\n")
            (repo / "scripts/local").write_text("#!/bin/sh\ncd apps/web && npm run lint:local\n")
            (repo / "scripts/unknown").write_text("#!/bin/sh\ntouch EXECUTED\n")
            (repo / "scripts/check-circular.js").write_text("throw new Error('never execute this fixture');\n")
            (repo / "AGENTS.md").write_text(
                "Run `scripts/local`, `scripts/unknown`, or `cd apps/web && npm run lint:mix`.\n"
                "**Required checks:** `scripts/check`\n"
            )
            (repo / "pnpm-workspace.yaml").write_text('packages:\n  - "apps/*"\n  - "packages/*"\n')
            (repo / "package.json").write_text(json.dumps({"packageManager": "pnpm@10", "scripts": {
                "lint": "eslint .",
                "typecheck:all": "pnpm typecheck:errors && pnpm typecheck:backend",
                "typecheck:errors": "tsc --noEmit --project packages/errors/tsconfig.json",
                "typecheck:backend": "pnpm --filter @fixture/backend typecheck",
                "typecheck:same": "pnpm typecheck:errors && tsc -p packages/errors/tsconfig.json",
                "circular": "node scripts/check-circular.js",
            }}))
            (repo / "packages/errors").mkdir(parents=True)
            (repo / "packages/errors/tsconfig.json").write_text("{}")
            (repo / "packages/errors/package.json").write_text('{"name": "@fixture/errors"}')
            (repo / "apps/backend").mkdir()
            (repo / "apps/backend/tsconfig.json").write_text("{}")
            (repo / "apps/backend/package.json").write_text(json.dumps({
                "name": "@fixture/backend", "scripts": {"typecheck": "vue-tsc --noEmit --project tsconfig.json", "noop": "true"},
            }))
            (checkout / "package.json").write_text(json.dumps({"packageManager": "npm@11", "scripts": {
                "lint:local": "eslint src",
                "typecheck:all": "npm run typecheck",
                "typecheck": "tsc --noEmit",
                "lint:mix": "npm run lint:local && eslint ../..",
                "lint:cycle": "npm run lint:cycle",
                "lint:opaque": "npm run lint:local && arbitrary-command",
            }}))
            git_run(["add", "."], cwd=repo)
            git_run(["commit", "-m", "Checks fixture"], cwd=repo)

            defaults = view("project", "onboard", "--factory", "fixture", "--check")
            assert defaults["settings"]["checks"]["full"] == ["scripts/check", "scripts/test"]
            assert defaults["settings"]["checks"]["required"] == ["scripts/check"]
            assert defaults["discovered_checks"]["required"] == ["scripts/check"]
            assert view("project", "onboard", "--factory", "fixture", "--check", "--no-required-checks")[
                "settings"
            ]["checks"]["required"] == []
            flags = ("--factory", "fixture", "--capability", f"mobile DB={recipe}",
                     "--capability", "local API=v1 recipe", "--phase-check", "scripts/local",
                     "--required-check", "scripts/check", "--full-check", "pnpm typecheck:all", "--full-check", "pnpm circular")
            preview = view("project", "onboard", "--check", *flags)
            assert not Path(preview["config_path"]).exists()
            audit = {item["command"]: item for item in preview["check_audit"]}
            assert audit["scripts/check"]["scope"] == "global", audit
            assert "apps/web/package.json" in audit["scripts/check"]["source"]
            assert audit["scripts/local"]["scope"] == "local"
            assert audit["scripts/local"]["targets"] == ["apps/web/src"]
            assert audit["scripts/local"]["selected"] == ["phase"]
            assert "AGENTS.md" in audit["scripts/local"]["discovered"]
            assert audit["scripts/unknown"]["scope"] == "unknown"
            aggregate = audit["pnpm typecheck:all"]
            assert aggregate["scope"] == "global", "separate workspace package checks form a global aggregate"
            assert aggregate["targets"] == ["apps/backend", "packages/errors"]
            assert "package.json scripts.typecheck:errors" in aggregate["source"]
            assert "apps/backend/package.json scripts.typecheck" in aggregate["source"]
            assert audit_command(repo, "pnpm typecheck:same")["scope"] == "unknown"
            assert audit_command(repo, "pnpm --filter @fixture/backend typecheck")["scope"] == "unknown"
            assert audit_command(repo, "pnpm --filter @fixture/backend noop")["no_op"]
            assert audit_command(repo, "pnpm --filter @fixture/missing typecheck")["scope"] == "unknown"
            assert audit["pnpm circular"]["scope"] == "unknown"
            assert "scripts/check-circular.js" in audit["pnpm circular"]["source"]
            assert {command: audit[command]["scope"] for command in (
                "cd apps/web && npm run lint:mix", "cd apps/web && npm run lint:cycle",
                "cd apps/web && npm run lint:opaque",
            )} == {
                "cd apps/web && npm run lint:mix": "global",
                "cd apps/web && npm run lint:cycle": "unknown",
                "cd apps/web && npm run lint:opaque": "unknown",
            }
            assert "scripts/check" not in preview["discovered_checks"]["phase"]
            assert not (repo / "EXECUTED").exists()
            assert audit_command(repo, "cd apps/web && eslint .")["targets"] == ["apps/web"]
            assert audit_command(repo, "eslint .")["scope"] == "global"
            assert audit_command(repo, "test -f src/app.py")["scope"] == "local"
            assert audit_command(repo, "test -f src/future.py && custom-check")["targets"] == ["src/future.py"]
            assert audit_command(repo, "tsc -p packages/errors/tsconfig.json")["scope"] == "unknown"
            assert audit_command(repo, "true")["no_op"]
            assert audit_command(repo, "eslint src; true")["no_op"]
            assert audit_command(repo, "eslint src || true")["no_op"]
            assert audit_command(repo, "scripts/test")["no_op"]
            assert audit_command(repo, "eslint src &&")["scope"] == "unknown"

            onboard = view("project", "onboard", *flags)
            project_cfg = Path(onboard["config"])
            original = project_cfg.read_bytes()
            assert onboard["settings"]["capabilities"] == {"mobile DB": recipe, "local API": "v1 recipe"}
            assert view("project", "show")["check_audit"] == onboard["check_audit"]
            assert view("project", "validate")["check_audit"] == onboard["check_audit"]
            assert view("project", "schema")["files"]["project.toml"]["sections"]["capabilities"]

            task = view("task", "start", "sample", "--goal", "Review settings", "--finish-target", "topic")
            ref = resolve_task_ref(task_id="sample", cwd=Path(task["worktree"]))
            st = load_state(ref)
            assert st["project_requirements"] == {"capabilities": onboard["settings"]["capabilities"],
                                                  "required": ["scripts/check"]}
            run, _ = read_task_run_toml(ref.task_dir)
            assert run["requirements"] == {} and "capabilities" not in run
            assert run["runtime"] == onboard["settings"]["runtime"]
            assert run["finish"]["target"] == "topic"
            assert "verification" not in run and run["checks"]["phases"] == {} and run["checks"]["rationale"] == {}
            run["requirements"] = {"mobile DB": recipe}
            run["checks"]["required"] = []
            run["checks"]["phases"] = {"1": ["cd apps/web && npm run lint:local"]}
            run["checks"]["rationale"] = {"1": "Checks the web component."}
            write_task_run_toml(ref.task_dir, run)
            persisted, _ = read_task_run_toml(ref.task_dir)
            assert persisted == run
            assert "verification" not in persisted
            config_view = view("task", "config", "show", "sample", cwd=ref.worktree)
            # A draft with no compiled plan still preserves mandatory project checks. [run#mandatory-checks]
            missing = "mandatory project check 'scripts/check' is missing from [checks].required"
            rejected = cli("task", "config", "check", "sample", cwd=ref.worktree, check=False)
            assert rejected.returncode and missing in rejected.stderr, rejected
            assert config_view["contract_problems"] == [missing], config_view
            task_audit = {item["command"]: item for item in config_view["check_audit"]}
            assert config_view["project_requirements"] == st["project_requirements"]
            assert task_audit["cd apps/web && npm run lint:local"]["selected"] == ["phases.1"]
            assert project_cfg.read_bytes() == original
            assert not (repo / "EXECUTED").exists()

            run["checks"]["required"] = ["scripts/check"]
            write_task_run_toml(ref.task_dir, run)
            assert view("task", "config", "check", "sample", cwd=ref.worktree)["ok"]

            original_run = (ref.task_dir / "run.toml").read_bytes()
            bad_run = {**run, "verification": {"2": {"hint": "Legacy verification block"}}}
            try:
                write_task_run_toml(ref.task_dir, bad_run)
            except RunweldError as exc:
                assert exc.code == "bad-run-config" and "verification" in exc.message.lower(), exc
            else:
                raise AssertionError("reject [verification] in run.toml")
            assert (ref.task_dir / "run.toml").read_bytes() == original_run
            (ref.task_dir / "run.toml").write_bytes(original_run + b'\n[verification."2"]\nhint = "Legacy"\n')
            try:
                read_task_run_toml(ref.task_dir)
            except RunweldError as exc:
                assert exc.code == "bad-run-config" and "verification" in exc.message.lower(), exc
            else:
                raise AssertionError("reject [verification] when reading run.toml")
            (ref.task_dir / "run.toml").write_bytes(original_run)
            project_cfg.write_bytes(original.replace(b'"local API" = "v1 recipe"', b'"local API" = false'))
            fail = cli("project", "validate", "--json", check=False)
            assert fail.returncode != 0 and "capabilities" in fail.stdout, fail.stdout


if __name__ == "__main__":
    unittest.main()
