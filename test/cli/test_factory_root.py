"""CLI tests for unified factories_root, portable factory cloning, and project linking."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cli_helpers import make_repo, run_cli

from runweld.ui.snapshot import build_global_snapshot


def run_json(args: list[str], *, cwd: Path) -> dict:
    proc = run_cli([*args, "--json"], cwd=cwd, check=True)
    return json.loads(proc.stdout)


def run_text(args: list[str], *, cwd: Path) -> str:
    return run_cli(args, cwd=cwd, check=True).stdout


def git_run(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


class FactoryRootTests(unittest.TestCase):
    def test_factory_root_clone_link_and_guides(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            tmp = Path(td).resolve()
            os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
            os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"
            os.environ["GIT_AUTHOR_NAME"] = "Test"
            os.environ["GIT_AUTHOR_EMAIL"] = "test@example.com"
            os.environ["GIT_COMMITTER_NAME"] = "Test"
            os.environ["GIT_COMMITTER_EMAIL"] = "test@example.com"
            os.environ.pop("RUNWELD_FACTORIES_DIR", None)

            # --- Machine A: unified factories_root + factory init without explicit path ---
            state_a = tmp / "state-a"
            os.environ["RUNWELD_STATE_DIR"] = str(state_a)

            # Default root is $RUNWELD_STATE_DIR/factories
            r_def = run_json(["factory", "root"], cwd=tmp)
            assert Path(r_def["factories_root"]).resolve() == (state_a / "factories").resolve()
            assert r_def["source"] == "default"

            # Custom configured root
            custom_root_a = tmp / "my-factories-a"
            r_set = run_json(["factory", "root", str(custom_root_a)], cwd=tmp)
            assert Path(r_set["factories_root"]).resolve() == custom_root_a.resolve()
            assert r_set["source"] == "configured"

            # Env override takes precedence over configured root
            env_root = tmp / "env-factories"
            os.environ["RUNWELD_FACTORIES_DIR"] = str(env_root)
            r_env = run_json(["factory", "root"], cwd=tmp)
            assert Path(r_env["factories_root"]).resolve() == env_root.resolve()
            assert r_env["source"] == "env"
            os.environ.pop("RUNWELD_FACTORIES_DIR", None)

            # Reset back to default
            r_reset = run_json(["factory", "root", "--reset"], cwd=tmp)
            assert Path(r_reset["factories_root"]).resolve() == (state_a / "factories").resolve()
            assert r_reset["source"] == "default"

            # Initialize factory `work` without passing <path> -> created under <factories_root>/work
            f_init = run_json(["factory", "init", "work"], cwd=tmp)
            run_json(
                [
                    "profile",
                    "add",
                    "fixture",
                    "--factory",
                    "work",
                    "--primary",
                    "gpt-5.4",
                    "--primary-provider",
                    "codex",
                    "--secondary",
                    "gpt-5.4-mini",
                    "--secondary-provider",
                    "codex",
                ],
                cwd=tmp,
            )
            work_dir_a = (state_a / "factories" / "work").resolve()
            assert Path(f_init["path"]).resolve() == work_dir_a
            assert (work_dir_a / "factory.toml").is_file()

            # Onboard a repo with a remote URL into `work`
            (tmp / "machine-a").mkdir(parents=True, exist_ok=True)
            app_a = make_repo(tmp / "machine-a", "billing-api")
            git_run(app_a, "remote", "add", "origin", "https://example.com/org/billing-api.git")
            run_json(["project", "onboard", "--factory", "work", "--profile", "fixture"], cwd=app_a)

            # Verify zero machine-local paths leaked into portable factory files
            for pfile in (work_dir_a / "factory.toml", work_dir_a / "projects" / "billing-api" / "project.toml"):
                content = pfile.read_text(encoding="utf-8")
                assert str(app_a) not in content, f"machine checkout path leaked into {pfile}"
                assert str(state_a) not in content, f"state_dir path leaked into {pfile}"

            # Commit the `work` factory as a portable Git repo (simulating remote factory repo)
            git_run(work_dir_a, "init", "-b", "main")
            git_run(work_dir_a, "add", ".")
            git_run(work_dir_a, "commit", "-m", "initial work factory")

            # --- Machine B (clean laptop / server): clone factory & link project ---
            state_b = tmp / "state-b"
            os.environ["RUNWELD_STATE_DIR"] = str(state_b)

            # `runweld next --json` on a fresh machine advertises unified factories_root + init/clone
            nxt = run_json(["next"], cwd=tmp)
            assert nxt["scope"] == "global"
            assert Path(nxt["factories_root"]).resolve() == (state_b / "factories").resolve()
            cmds = [a.get("command", "") for a in nxt.get("actions", [])]
            assert any("factory init" in c for c in cmds), f"missing factory init action: {cmds}"
            assert any("factory clone" in c for c in cmds), f"missing factory clone action: {cmds}"

            # Clone `work` into Machine B's unified factories_root without passing <path>
            cloned = run_json(["factory", "clone", "work", str(work_dir_a)], cwd=tmp)
            work_dir_b = (state_b / "factories" / "work").resolve()
            assert Path(cloned["path"]).resolve() == work_dir_b
            assert (work_dir_b / "factory.toml").is_file()
            assert [d["slug"] for d in cloned["defined_projects"]] == ["billing-api"]

            # Snapshot exposes state_dir, factories_root, and unlinked defined_projects
            snap, _ = build_global_snapshot()
            assert Path(snap["state_dir"]).resolve() == state_b.resolve()
            assert Path(snap["factories_root"]).resolve() == (state_b / "factories").resolve()
            assert snap["factories_root_source"] == "default"
            work_snap = next(f for f in snap["factories"] if f["name"] == "work")
            assert work_snap["defined_projects"] == [
                {"slug": "billing-api", "remote": "https://example.com/org/billing-api.git", "linked": False}
            ]

            # Link local checkout on Machine B via CLI
            (tmp / "machine-b").mkdir(parents=True, exist_ok=True)
            app_b = make_repo(tmp / "machine-b", "billing-api")
            git_run(app_b, "remote", "add", "origin", "https://example.com/org/billing-api.git")
            linked_res = run_json(["project", "link", "--factory", "work", "--slug", "billing-api"], cwd=app_b)
            assert linked_res["key"] == "work/billing-api"

            snap2, _ = build_global_snapshot()
            work_snap2 = next(f for f in snap2["factories"] if f["name"] == "work")
            assert work_snap2["defined_projects"][0]["linked"] is True
            assert any(p["key"] == "work/billing-api" for p in snap2["projects"])

            # CLI: custom factories_root + factory init (--git/--remote) + factory clone + factory add
            custom_root_b = tmp / "custom-root-b"
            upd = run_json(["factory", "root", str(custom_root_b)], cwd=tmp)
            assert Path(upd["factories_root"]).resolve() == custom_root_b.resolve()
            assert upd["source"] == "configured"

            snap_custom, _ = build_global_snapshot()
            assert Path(snap_custom["factories_root"]).resolve() == custom_root_b.resolve()
            assert snap_custom["factories_root_source"] == "configured"

            cli_inited = run_json(
                ["factory", "init", "personal", "--git", "--remote", "https://example.com/you/personal-factory.git"],
                cwd=tmp,
            )
            personal_dir_b = (custom_root_b / "personal").resolve()
            assert Path(cli_inited["path"]).resolve() == personal_dir_b
            assert (personal_dir_b / ".git").is_dir(), "--git must initialize a Git repo in the factory"
            assert cli_inited.get("git", {}).get("initialized") is True
            assert cli_inited.get("git", {}).get("remote") == "https://example.com/you/personal-factory.git"
            rem_proc = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=str(personal_dir_b),
                stdout=subprocess.PIPE,
                text=True,
                check=True,
            )
            assert rem_proc.stdout.strip() == "https://example.com/you/personal-factory.git"

            cli_cloned = run_json(["factory", "clone", "work-copy", str(work_dir_a), "--branch", "main"], cwd=tmp)
            assert Path(cli_cloned["path"]).resolve() == (custom_root_b / "work-copy").resolve()

            # Reset factories_root via CLI and verify snapshot reflects default root again
            rst = run_json(["factory", "root", "--reset"], cwd=tmp)
            assert rst["source"] == "default"

            snap_reset, _ = build_global_snapshot()
            assert Path(snap_reset["factories_root"]).resolve() == (state_b / "factories").resolve()
            assert snap_reset["factories_root_source"] == "default"

            # Existing factory registration via `factory add` (escape hatch)
            extra_dir = tmp / "extra-factory"
            run_json(["factory", "init", "tmp-f", str(extra_dir)], cwd=tmp)
            run_json(["factory", "remove", "tmp-f"], cwd=tmp)
            added = run_json(["factory", "add", "extra", str(extra_dir)], cwd=tmp)
            assert Path(added["path"]).resolve() == extra_dir.resolve()

            # --- Agent help & onboarding guides ---
            agents_help = run_text(["help", "agents"], cwd=tmp)
            for token in ("factories_root", "factory root", "factory clone", "factory init", "project link"):
                assert token in agents_help, f"missing {token!r} in `runweld help agents`"

            for topic in ("factory", "install", "setup", "onboard"):
                guide = run_text(["help", "guide", topic], cwd=tmp)
                assert "factory clone" in guide and "factory root" in guide, f"guide {topic} missing factory clone/root"

            fac_help = run_text(["help", "factory"], cwd=tmp)
            assert "clone" in fac_help and "root" in fac_help


if __name__ == "__main__":
    unittest.main()
