"""CLI tests for command tree invariants, help routes, stage guards, and branch verification."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest

from cli_helpers import (
    REPO_ROOT,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    stop_test_runtime,
    write_run_contract,
)

from runweld.cli.parser import build_parser
from runweld.errors import RunweldError
from runweld.git_ops.verify import current_branch, require_on_branch
from runweld.state.schema import NOTE_CAUSES, STAGES


class GuardsTests(unittest.TestCase):
    def test_command_tree_and_help_routes(self) -> None:
        # 1. Exact command tree and zero removed/legacy commands
        parser = build_parser()
        expected_l1 = {
            "help",
            "factory",
            "project",
            "next",
            "task",
            "profile",
            "ui",
            "daemon",
            "resources",
            "inbox",
            "run",
            "stop",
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
        }
        assert set(parser.subcommand_map.keys()) == expected_l1, set(parser.subcommand_map.keys())
        assert "approve" not in parser.subcommand_map["spec"].subcommand_map
        assert "grill" not in parser.subcommand_map
        assert STAGES == ("clarify", "prototype", "plan", "build", "review", "judge", "human-gate", "finish")
        assert "grill" not in STAGES and "spec" not in STAGES
        assert "clarify-miss" in NOTE_CAUSES and "grill-miss" not in NOTE_CAUSES
        assert "session" not in parser.subcommand_map
        assert "admin" not in parser.subcommand_map
        assert "onboard" not in parser.subcommand_map
        assert "models" in parser.subcommand_map["tools"].subcommand_map
        assert {"install", "status", "uninstall"} <= set(parser.subcommand_map["skills"].subcommand_map.keys())
        assert "skip" not in parser.subcommand_map["plan"].subcommand_map
        assert "skip" not in parser.subcommand_map["clarify"].subcommand_map["bug"].subcommand_map
        assert "new" not in parser.subcommand_map["task"].subcommand_map["config"].subcommand_map

        # 2. Check both help routes on one parser and exercise the launcher once per form.
        paths: list[list[str]] = []

        def walk(node, prefix):
            for name, child in sorted(node.subcommand_map.items()):
                cur = [*prefix, name]
                paths.append(cur)
                walk(child, cur)

        walk(parser, [])
        assert len(paths) > 70

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            for path in paths:
                with redirect_stdout(StringIO()) as command:
                    args = parser.parse_args(["help", *path])
                    assert args.handler(args) == 0, path
                with redirect_stdout(StringIO()) as flag:
                    try:
                        parser.parse_args([*path, "--help"])
                    except SystemExit as exc:
                        assert exc.code == 0, path
                    else:
                        raise AssertionError(f"--help did not exit for {path}")
                assert command.getvalue() and command.getvalue() == flag.getvalue(), path

            h1 = run_cli(["help", "task", "start"], cwd=tmp, state_dir=sdir, check=True)
            h2 = run_cli(["task", "start", "--help"], cwd=tmp, state_dir=sdir, check=True)
            assert h1.stdout and h1.stdout == h2.stdout
            bad = run_cli(["help", "unknown-cmd"], cwd=tmp, state_dir=sdir)
            assert bad.returncode == 2 and "unknown-help" in bad.stderr
            removed_sess = run_cli(["session", "foo"], cwd=tmp, state_dir=sdir)
            assert removed_sess.returncode != 0, removed_sess

    def test_guards_and_stage_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            # 3. Guard holes, zero-footprint onboarding, factory knowledge, and 4 contract regressions
            repo = make_repo(tmp)
            try:
                # Unlinked repo refuses task start
                r = run_cli(["task", "start", "alpha", "--goal", "Test"], cwd=repo, state_dir=sdir)
                assert r.returncode != 0 and "not-onboarded" in r.stderr

                fdir = onboard_repo(repo, state_dir=sdir)
                # Write factory-hosted AGENTS.md, lesson, and local secrets template
                (fdir / "projects" / "project" / "AGENTS.md").write_text("# Factory Rules for Project\n", encoding="utf-8")
                run_cli(
                    ["project", "lesson", "add", "--text", "Keep imports stdlib-only", "--role", "implementer"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                sec_info = json.loads(
                    run_cli(["project", "secrets", "--init", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert Path(sec_info["path"]).is_file()

                info = json.loads(
                    run_cli(
                        ["task", "start", "alpha", "--goal", "Guard tests", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                tree = Path(info["worktree"])
                tdir = Path(info["task_dir"])

                # External worktree & invisible AGENTS.md symlink under .git/info/exclude
                assert not tree.is_relative_to(repo), "worktree must live outside target repo"
                assert (tree / "AGENTS.md").is_symlink()
                assert git_run(["status", "--porcelain"], cwd=tree) == ""
                assert git_run(["status", "--porcelain"], cwd=repo) == ""

                # `runweld next --details` injects factory knowledge (AGENTS.md + lessons)
                nxt_det = run_cli(["next", "--details"], cwd=tree, state_dir=sdir, check=True)
                assert "Factory Rules for Project" in nxt_det.stdout
                assert "Keep imports stdlib-only" in nxt_det.stdout

                # Stage guards refuse out-of-stage calls
                for cmd in (
                    ["spec", "apply"],
                    ["plan", "start"],
                    ["build", "start"],
                    ["build", "decision", "--question", "q", "--from", "s", "--answer", "a", "--why", "w", "--cost", "c"],
                    ["human-gate", "note", "add", "--text", "hi", "--cause", "bug"],
                    ["review", "start"],
                    ["judge", "land", "backup"],
                    ["finish", "apply"],
                ):
                    res = run_cli(cmd, cwd=tree, state_dir=sdir)
                    assert res.returncode != 0 and "wrong-stage" in res.stderr, f"expected wrong-stage for {cmd}: {res.stderr}"

                # Regression #1: clarify done cannot wipe open questions; clearing preserves Q&A history
                run_cli(["clarify", "start"], cwd=tree, state_dir=sdir, check=True)
                run_cli(["clarify", "save", "--question", "Whose orders are visible?"], cwd=tree, state_dir=sdir, check=True)
                res = run_cli(
                    ["clarify", "done", "--result", "Discussed", "--by", "Oleg", "--words", "ok"],
                    cwd=tree,
                    state_dir=sdir,
                )
                assert res.returncode != 0 and "open-questions" in res.stderr
                saved_g = json.loads(
                    run_cli(
                        ["clarify", "save", "--clear-questions", "--result", "Own orders only", "--json"],
                        cwd=tree,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                assert saved_g["questions"] == [] and saved_g["qa"] == [
                    {"question": "Whose orders are visible?", "answer": "Own orders only"}
                ], saved_g
                run_cli(
                    ["clarify", "done", "--result", "Own orders only", "--by", "Oleg", "--words", "approved clarify"],
                    cwd=tree,
                    state_dir=sdir,
                    check=True,
                )

                # Regression #2: prototype done requires existing artifact
                run_cli(["prototype", "start"], cwd=tree, state_dir=sdir, check=True)
                res = run_cli(
                    ["prototype", "done", "--result", "Looks fine", "--by", "Oleg", "--words", "ok"],
                    cwd=tree,
                    state_dir=sdir,
                )
                assert res.returncode != 0 and "missing-artifact" in res.stderr
                proto = tdir / "artifacts" / "v1.html"
                proto.write_text("<p>v1</p>\n", encoding="utf-8")
                run_cli(
                    [
                        "prototype",
                        "done",
                        "--result",
                        "Picked v1",
                        "--artifact",
                        str(proto),
                        "--by",
                        "Oleg",
                        "--words",
                        "approved prototype",
                    ],
                    cwd=tree,
                    state_dir=sdir,
                    check=True,
                )

                # Prototype -> Plan stage -> editable run.toml binding -> single-session build + optional handoff + territory & grant enforcement
                run_toml = tdir / "run.toml"
                assert run_toml.is_file(), "task start must create editable <task>/run.toml"
                run_cli(["plan", "start"], cwd=tree, state_dir=sdir, check=True)

                # Bundled resources/workflow/plan/references/example.md compiles cleanly end-to-end
                example_plan = (REPO_ROOT / "resources" / "workflow" / "plan" / "references" / "example.md").read_text(
                    encoding="utf-8"
                )
                (tdir / "plan.md").write_text(example_plan, encoding="utf-8")
                run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)

                # Plan cycle detection (P1 -> P2 -> P1) MUST fail with bad-plan and report the cycle chain
                (tdir / "plan.md").write_text(
                    "# Cyclic\n\n## Phases\n\n### Phase 1: One\nTerritory: src/a.py\nWaits: 2\n\n### Phase 2: Two\nTerritory: src/b.py\nWaits: 1\n\n## Done\n\n1. Works\n",
                    encoding="utf-8",
                )
                cyc_res = run_cli(["plan", "compile"], cwd=tree, state_dir=sdir)
                assert (
                    cyc_res.returncode != 0 and "bad-plan" in cyc_res.stderr and "P1 -> P2 -> P1" in cyc_res.stderr
                ), cyc_res.stderr

                # Transitive territory dependency + backticks around Territory paths MUST compile cleanly
                (tdir / "plan.md").write_text(
                    "# Transitive\n\n## Phases\n\n### Phase 1: First\nTerritory: `src/shared/`\nWaits: none\n\n### Phase 2: Mid\nTerritory: src/mid/\nWaits: 1\n\n### Phase 3: Last\nTerritory: `src/shared/`\nWaits: 2\n\n## Done\n\n1. Works\n",
                    encoding="utf-8",
                )
                trans_out = json.loads(
                    run_cli(["plan", "compile", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
                )
                assert trans_out["phases"] == 3

                (tdir / "plan.md").write_text(
                    "# Guard tests\n\n## Phases\n\n### Phase 1: App\nTerritory: src/app.py\nWaits: none\n\n### Phase 2: Extra\nTerritory: src/extra.py\nWaits: 1\n\n## Done\n\n1. Works\n",
                    encoding="utf-8",
                )
                run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
                write_run_contract(
                    tdir,
                    phase_checks={1: ["test -f src/app.py"], 2: ["test -f src/extra.py"]},
                    verification={
                        1: {
                            "setup": "Use app.py and extra.py from the task worktree",
                            "action": "Import both modules",
                            "interactions": ["Call greet from src.app"],
                            "expected": "greet returns the fixture greeting and both modules load",
                            "cleanup": "Remove the Python import cache",
                            "needs": [],
                            "mocks": [],
                        }
                    },
                )
                (tdir / "summary.md").write_text("Two sequential phases.\n", encoding="utf-8")
                rev1 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)[
                    "revision"
                ]
                # Editing run.toml after plan review MUST invalidate revision hash
                run_toml.write_text(
                    run_toml.read_text(encoding="utf-8").replace('model = "gpt-5-mini"', 'model = "gpt-5-custom"'),
                    encoding="utf-8",
                )
                stale = run_cli(
                    ["plan", "approve", "--revision", rev1, "--by", "Oleg", "--words", "go"],
                    cwd=tree,
                    state_dir=sdir,
                )
                assert stale.returncode != 0 and "review-stale" in stale.stderr
                # Live `task executors` reflects edited run.toml before approval
                ex_live = json.loads(
                    run_cli(["task", "executors", "alpha", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert ex_live["tiers"]["secondary"]["model"] == "gpt-5-custom"
                rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)[
                    "revision"
                ]
                assert rev != rev1
                satisfy_baseline(cwd=tree, state_dir=sdir)
                run_cli(
                    ["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"],
                    cwd=tree,
                    state_dir=sdir,
                    check=True,
                )
                # Post-approval edits to run.toml do NOT silently alter frozen executors and are flagged as drifted
                run_toml.write_text(
                    run_toml.read_text(encoding="utf-8").replace('model = "gpt-5-custom"', 'model = "gpt-5-drifted"'),
                    encoding="utf-8",
                )
                ex_frozen = json.loads(
                    run_cli(["task", "executors", "alpha", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert ex_frozen["tiers"]["secondary"]["model"] == "gpt-5-custom" and ex_frozen["drifted"] is True

                # Single-session build works without any terminal-multiplexer handoff (even if HERDR env vars are present)
                env_with_herdr = {"HERDR_WORKSPACE_ID": "w1", "HERDR_PANE_ID": "w1:p1"}
                nxt_build = json.loads(
                    run_cli(["next", "--json"], cwd=tree, env=env_with_herdr, state_dir=sdir, check=True).stdout
                )
                nxt_cmds = [a.get("command") or "" for a in nxt_build["actions"]]
                assert any("runweld build phase start 1" in c for c in nxt_cmds)
                assert not any("herdr" in c for c in nxt_cmds)

                # Legacy `task handoff` was removed in favor of top-level `runweld handoff`
                res_legacy = run_cli(["task", "handoff"], cwd=tree, state_dir=sdir)
                assert res_legacy.returncode != 0

                # Grant to waiting phase MUST be refused
                res = run_cli(["build", "grant", "1", "README.md"], cwd=tree, env=env_with_herdr, state_dir=sdir)
                assert res.returncode != 0 and "phase-not-active" in res.stderr

                # Territory violation on phase done MUST be refused until granted
                run_cli(["build", "phase", "start", "1"], cwd=tree, env=env_with_herdr, state_dir=sdir, check=True)
                (tree / "README.md").write_text("# Edited\n", encoding="utf-8")
                git_run(["add", "README.md"], cwd=tree)
                git_run(["commit", "-m", "touch outside"], cwd=tree)
                sha = git_run(["rev-parse", "HEAD"], cwd=tree)
                run_cli(
                    [
                        "build",
                        "phase",
                        "report",
                        "1",
                        "--became",
                        "Edited README",
                        "--commit",
                        sha,
                        "--check",
                        "test -f src/app.py",
                        "passed",
                    ],
                    cwd=tree,
                    state_dir=sdir,
                    check=True,
                )
                res = run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=sdir)
                assert res.returncode != 0 and "outside-territory" in res.stderr
                run_cli(["build", "grant", "1", "README.md"], cwd=tree, state_dir=sdir, check=True)
                run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=sdir, check=True)

                # Task cancel closes task permanently
                run_cli(
                    ["task", "cancel", "--by", "Oleg", "--reason", "Done testing"],
                    cwd=tree,
                    state_dir=sdir,
                    check=True,
                )
                res = run_cli(["build", "phase", "start", "2"], cwd=tree, state_dir=sdir)
                assert res.returncode != 0 and "task-closed" in res.stderr

                # `runweld next alpha` on cancelled task works in both text and --json modes
                nxt_cancel_txt = run_cli(["next", "alpha"], cwd=repo, state_dir=sdir, check=True)
                assert "alpha" in nxt_cancel_txt.stdout and "cancelled" in nxt_cancel_txt.stdout
                nxt_cancel_json = json.loads(
                    run_cli(["next", "alpha", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert nxt_cancel_json["status"] == "cancelled"
                assert nxt_cancel_json["worktree"] and nxt_cancel_json["task_dir"] and nxt_cancel_json["branch"]
                assert nxt_cancel_json["actions"] == []

                # Spec drift detection & recovery (unified plan Iron Gate #1 + post-approval spec drift)
                beta = json.loads(
                    run_cli(
                        ["task", "start", "beta", "--goal", "Spec drift tests", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                tree_b, tdir_b = Path(beta["worktree"]), Path(beta["task_dir"])
                complete_clarify(result="Testing spec drift", cwd=tree_b, state_dir=sdir)
                run_cli(
                    ["prototype", "skip", "--by", "Oleg", "--words", "Backend only"],
                    cwd=tree_b,
                    state_dir=sdir,
                    check=True,
                )
                run_cli(["spec", "start"], cwd=tree_b, state_dir=sdir, check=True)
                spec_v1 = "# Alpha Rules\n\n## Why\nConsistent behavior.\n\n## Spec\n+ core#rule1\nAbout: Core rules\nMust return hi.\nWhy: Stable API.\nDone: greet() returns hi.\n"
                (tdir_b / "spec.md").write_text(spec_v1, encoding="utf-8")
                run_cli(["spec", "check"], cwd=tree_b, state_dir=sdir, check=True)

                run_cli(["plan", "start"], cwd=tree_b, state_dir=sdir, check=True)
                (tdir_b / "plan.md").write_text(
                    "# Spec drift tests\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Works — you check\n",
                    encoding="utf-8",
                )
                (tdir_b / "summary.md").write_text("Single phase.\n", encoding="utf-8")
                run_cli(["plan", "compile"], cwd=tree_b, state_dir=sdir, check=True)
                write_run_contract(tdir_b, phase_checks={1: ["test -f src/app.py"]})
                rev_b1 = json.loads(
                    run_cli(["plan", "review", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout
                )["revision"]

                # Editing spec.md after plan review invalidates the reviewed revision hash
                spec_v2 = "# Alpha Rules\n\n## Why\nConsistent behavior.\n\n## Spec\n+ core#rule1\nAbout: Core rules\nMust return hello.\nWhy: Friendlier API.\nDone: greet() returns hello.\n"
                (tdir_b / "spec.md").write_text(spec_v2, encoding="utf-8")
                dr = run_cli(
                    ["plan", "approve", "--revision", rev_b1, "--by", "Oleg", "--words", "ok"],
                    cwd=tree_b,
                    state_dir=sdir,
                )
                assert dr.returncode != 0 and "review-stale" in dr.stderr, f"expected review-stale: {dr.stderr}"

                run_cli(["plan", "compile"], cwd=tree_b, state_dir=sdir, check=True)
                rev_b = json.loads(
                    run_cli(["plan", "review", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout
                )["revision"]
                assert rev_b != rev_b1
                satisfy_baseline(cwd=tree_b, state_dir=sdir)
                run_cli(
                    ["plan", "approve", "--revision", rev_b, "--by", "Oleg", "--words", "Go"],
                    cwd=tree_b,
                    state_dir=sdir,
                    check=True,
                )

                run_cli(["build", "phase", "start", "1"], cwd=tree_b, state_dir=sdir, check=True)
                (tree_b / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
                git_run(["add", "src/app.py"], cwd=tree_b)
                git_run(["commit", "-m", "feat: return hello"], cwd=tree_b)
                head_b = git_run(["rev-parse", "HEAD"], cwd=tree_b)
                run_cli(
                    [
                        "build",
                        "phase",
                        "report",
                        "1",
                        "--became",
                        "Updated greet",
                        "--commit",
                        head_b,
                        "--check",
                        "test -f src/app.py",
                        "passed",
                    ],
                    cwd=tree_b,
                    state_dir=sdir,
                    check=True,
                )
                run_cli(["build", "phase", "done", "1"], cwd=tree_b, state_dir=sdir, check=True)

                (tdir_b / "spec.md").write_text(spec_v2 + "\n<!-- drifted -->\n", encoding="utf-8")
                rs_drift = run_cli(["review", "start"], cwd=tree_b, state_dir=sdir)
                assert rs_drift.returncode != 0 and "spec-drifted" in rs_drift.stderr, rs_drift.stderr
                assert not (tree_b / "docs" / "spec").exists()
                assert git_run(["rev-parse", "HEAD"], cwd=tree_b) == head_b

                (tdir_b / "spec.md").write_text(spec_v2, encoding="utf-8")
                run_cli(["review", "start"], cwd=tree_b, state_dir=sdir, check=True)
                assert (tree_b / "docs" / "spec").is_dir()

                # Review commands work directly in the same session regardless of HERDR env vars
                run_cli(["review", "brief"], cwd=tree_b, env=env_with_herdr, state_dir=sdir, check=True)
                run_cli(
                    ["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0"],
                    cwd=tree_b,
                    env=env_with_herdr,
                    state_dir=sdir,
                    check=True,
                )
                nxt_rev = json.loads(
                    run_cli(["next", "--json"], cwd=tree_b, env=env_with_herdr, state_dir=sdir, check=True).stdout
                )
                assert all(a["kind"] != "wait" for a in nxt_rev["actions"])

                (tdir_b / "spec.md").write_text(spec_v2 + "\n<!-- drifted in review -->\n", encoding="utf-8")
                sa_drift = run_cli(["spec", "apply"], cwd=tree_b, state_dir=sdir)
                assert sa_drift.returncode != 0 and "spec-drifted" in sa_drift.stderr, sa_drift.stderr

                # Bug clarify flow: refuses skip (`clarify skip` and `skip`), preserves Q&A, advances straight to `plan`
                bug_t = json.loads(
                    run_cli(
                        ["task", "start", "bug-clarify", "--bug", "--goal", "Fix null crash", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                tree_bug, tdir_bug = Path(bug_t["worktree"]), Path(bug_t["task_dir"])
                assert bug_t["stage"] == "clarify"
                res = run_cli(["clarify", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree_bug, state_dir=sdir)
                assert res.returncode != 0 and "invalid choice" in res.stderr, res.stderr
                res = run_cli(["skip", "--by", "Oleg", "--words", "skip"], cwd=tree_bug, state_dir=sdir)
                assert res.returncode != 0 and "not-skippable" in res.stderr, res.stderr
                run_cli(["clarify", "bug", "start"], cwd=tree_bug, state_dir=sdir, check=True)
                run_cli(
                    [
                        "clarify",
                        "bug",
                        "save",
                        "--context",
                        "Observed on empty input",
                        "--option",
                        "Return empty string",
                        "--option",
                        "Raise ValueError",
                        "--question",
                        "Expected behavior on empty input?",
                        "--result",
                        "Reproduced crash on empty string",
                    ],
                    cwd=tree_bug,
                    state_dir=sdir,
                    check=True,
                )
                nxt_bug = json.loads(
                    run_cli(["next", "--details", "--json"], cwd=tree_bug, state_dir=sdir, check=True).stdout
                )
                assert nxt_bug["stage"] == "clarify" and nxt_bug["display_status"]["checkpoint"] == "clarify-bug", nxt_bug
                assert any("runweld clarify bug save" in (a.get("command") or "") for a in nxt_bug["actions"]), nxt_bug[
                    "actions"
                ]
                red_patch = tdir_bug / "artifacts" / "bug-clarify.red.patch"
                red_patch.parent.mkdir(parents=True, exist_ok=True)
                red_patch.write_text("diff --git a/app.py b/app.py\n", encoding="utf-8")
                res = run_cli(
                    [
                        "clarify",
                        "bug",
                        "done",
                        "--result",
                        "Null guard missing",
                        "--command",
                        "scripts/test",
                        "--artifact",
                        str(red_patch),
                        "--by",
                        "Oleg",
                        "--words",
                        "ok",
                    ],
                    cwd=tree_bug,
                    state_dir=sdir,
                )
                assert res.returncode != 0 and "open-questions" in res.stderr, res.stderr
                bug_cleared = json.loads(
                    run_cli(
                        ["clarify", "bug", "save", "--clear-questions", "--answer", "Return empty string", "--json"],
                        cwd=tree_bug,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                assert (
                    bug_cleared["questions"] == [] and bug_cleared["qa"][0]["answer"] == "Return empty string"
                ), bug_cleared
                bug_done = json.loads(
                    run_cli(
                        [
                            "clarify",
                            "bug",
                            "done",
                            "--result",
                            "Null guard missing",
                            "--command",
                            "scripts/test",
                            "--artifact",
                            str(red_patch),
                            "--by",
                            "Oleg",
                            "--words",
                            "confirmed",
                            "--json",
                        ],
                        cwd=tree_bug,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                assert bug_done["stage"] == "plan", bug_done

                # Global `runweld next` & `runweld task list` work from outside any git repo
                g_next = json.loads(run_cli(["next", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
                assert g_next["scope"] == "global" and any(t["id"] == "beta" for t in g_next["tasks"])
                g_list = json.loads(run_cli(["task", "list", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
                assert any(t["id"] == "beta" and t["project"] == "work/project" for t in g_list)

                # `require_on_branch` ignores leaked GIT_DIR/GIT_WORK_TREE, names detached HEAD, and surfaces real git stderr
                other_repo = make_repo(tmp, "other-detached")
                git_run(["checkout", "--detach", "HEAD"], cwd=other_repo)
                old_git_dir = os.environ.get("GIT_DIR")
                old_git_wt = os.environ.get("GIT_WORK_TREE")
                try:
                    os.environ["GIT_DIR"] = str(other_repo / ".git")
                    os.environ["GIT_WORK_TREE"] = str(other_repo)
                    assert current_branch(tree_bug) == "runweld/bug-clarify", current_branch(tree_bug)
                    require_on_branch(tree_bug, "runweld/bug-clarify")
                finally:
                    if old_git_dir is None:
                        os.environ.pop("GIT_DIR", None)
                    else:
                        os.environ["GIT_DIR"] = old_git_dir
                    if old_git_wt is None:
                        os.environ.pop("GIT_WORK_TREE", None)
                    else:
                        os.environ["GIT_WORK_TREE"] = old_git_wt

                try:
                    require_on_branch(other_repo, "main")
                    raise AssertionError("expected wrong-branch on detached HEAD")
                except RunweldError as exc:
                    assert exc.code == "wrong-branch" and "detached HEAD at" in exc.message, (exc.code, exc.message)

                not_a_repo = tmp / "not-a-repo"
                not_a_repo.mkdir()
                try:
                    require_on_branch(not_a_repo, "main")
                    raise AssertionError("expected git-error outside a git repository")
                except RunweldError as exc:
                    assert exc.code == "git-error" and "cannot determine Git branch" in exc.message, (
                        exc.code,
                        exc.message,
                    )
            finally:
                stop_test_runtime(repo, sdir)


if __name__ == "__main__":
    unittest.main()
