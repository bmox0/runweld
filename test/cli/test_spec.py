"""CLI integration tests for spec validation, Iron Gate #1 approval, drift guard, and templates."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from runweld.spec.engine import show_spec
from runweld.state.store import mutate_state, resolve_task_ref
from cli_helpers import (
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


class TestSpecWorkflow(unittest.TestCase):
    def test_spec_validation_approval_and_drift_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=sdir)

            # Task 1: add rule `+ auth#login` — unified Iron Gate #1 (spec validated & approved atomically at plan approve)
            t1 = json.loads(run_cli(["task", "start", "add-auth", "--goal", "Add auth", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree1, tdir1 = Path(t1["worktree"]), Path(t1["task_dir"])
            assert t1["stage"] == "clarify"
            complete_clarify(result="Check passwords before granting access.", cwd=tree1, state_dir=sdir)
            p_skip = json.loads(run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip prototype", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
            assert p_skip["stage"] == "plan", f"prototype skip must transition directly to plan: {p_skip}"

            # Standalone `spec approve` is removed from the CLI
            rm_spec_approve = run_cli(["spec", "approve", "--by", "Oleg", "--words", "ok"], cwd=tree1, state_dir=sdir)
            assert rm_spec_approve.returncode != 0

            # `spec start` works during `plan` stage
            run_cli(["spec", "start"], cwd=tree1, state_dir=sdir, check=True)
            run_cli(["plan", "start"], cwd=tree1, state_dir=sdir, check=True)
            # Plan compiles WITHOUT any Gate: line
            write_run_contract(tdir1, phase_checks={1: ["test -f src/auth.py"]})
            (tdir1 / "plan.md").write_text("# Auth\n\n## Phases\n\n### Phase 1: Auth\nTerritory: src/auth.py\nWaits: none\n\n## Done\n\n1. Password checked — you check\n", encoding="utf-8")
            (tdir1 / "summary.md").write_text("Add src/auth.py.\n", encoding="utf-8")

            # Missing About: on new area -> MUST fail `spec check`, `plan compile`, `plan review`, AND `plan approve`!
            (tdir1 / "spec.md").write_text("# Auth\n\n## Why\nSecurity.\n\n## Spec\n+ auth#login\nRequire password.\nWhy: Protect accounts.\nDone: Invalid password rejected.\n", encoding="utf-8")
            assert "bad-spec" in run_cli(["spec", "check"], cwd=tree1, state_dir=sdir).stderr
            assert "bad-spec" in run_cli(["plan", "compile"], cwd=tree1, state_dir=sdir).stderr
            assert "bad-spec" in run_cli(["plan", "review"], cwd=tree1, state_dir=sdir).stderr

            # Add About: -> passes `spec check`, `plan compile`, and `plan review`
            (tdir1 / "spec.md").write_text("# Auth\n\n## Why\nSecurity.\n\n## Spec\n+ auth#login\nAbout: Authentication rules\nRequire password.\nWhy: Protect accounts.\nDone: Invalid password rejected.\n", encoding="utf-8")
            run_cli(["spec", "check"], cwd=tree1, state_dir=sdir, check=True)
            # `spec apply` MUST refuse before `review` stage!
            assert "wrong-stage" in run_cli(["spec", "apply"], cwd=tree1, state_dir=sdir).stderr

            compiled = json.loads(run_cli(["plan", "compile", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
            assert "gate_level" not in compiled, compiled
            rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)["revision"]

            # Editing spec.md into an invalid state AFTER `plan review` MUST fail `plan approve`
            (tdir1 / "spec.md").write_text("# Auth\n\n## Why\nSecurity.\n\n## Spec\n+ auth#login\nBroken.\n", encoding="utf-8")
            bad_app = run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree1, state_dir=sdir)
            assert bad_app.returncode != 0 and "bad-spec" in bad_app.stderr, bad_app.stderr

            # Editing spec.md validly after `plan review` invalidates stale revision
            (tdir1 / "spec.md").write_text("# Auth\n\n## Why\nSecurity updated.\n\n## Spec\n+ auth#login\nAbout: Authentication rules\nRequire password.\nWhy: Protect accounts.\nDone: Invalid password rejected.\n", encoding="utf-8")
            stale_app = run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree1, state_dir=sdir)
            assert stale_app.returncode != 0 and "review-stale" in stale_app.stderr, stale_app.stderr

            # Re-review & atomically approve spec + plan at Iron Gate #1
            satisfy_baseline(cwd=tree1, state_dir=sdir)
            rev2 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)["revision"]
            approved = json.loads(run_cli(["plan", "approve", "--revision", rev2, "--by", "Oleg", "--words", "go", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
            assert approved["stage"] == "build" and approved["spec"]["none"] is False and approved["spec"]["status"] == "approved"

            # Build -> Review (applies docs/spec/auth.md without creating docs/spec/archive/)
            run_cli(["build", "phase", "start", "1"], cwd=tree1, state_dir=sdir, check=True)
            (tree1 / "src" / "auth.py").write_text("def check(pw): return len(pw) >= 8\n", encoding="utf-8")
            git_run(["add", "src/auth.py"], cwd=tree1)
            git_run(["commit", "-m", "feat: auth"], cwd=tree1)
            sha = git_run(["rev-parse", "HEAD"], cwd=tree1)
            run_cli(["build", "phase", "report", "1", "--became", "Added auth", "--commit", sha, "--check", "test -f src/auth.py", "passed"], cwd=tree1, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree1, state_dir=sdir, check=True)
            run_cli(["review", "start"], cwd=tree1, state_dir=sdir, check=True)
            assert not (tree1 / "docs" / "spec" / "archive").exists(), "docs/spec/archive must not be created"
            assert (tree1 / "docs" / "spec" / "auth.md").is_file()
            assert (tree1 / "docs" / "spec" / "README.md").is_file()

            # Verify spec list & spec show inside tree1
            listed = json.loads(run_cli(["spec", "list", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
            assert any(i["id"] == "auth#login" for i in listed)
            shown = json.loads(run_cli(["spec", "show", "auth#login", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
            assert shown["why"] == "Protect accounts."
            assert "archive" not in shown
            assert isinstance(shown["history"], list) and len(shown["history"]) == 1, shown
            assert "docs(spec): apply specification for add-auth" in shown["history"][0], shown
            shown_txt = run_cli(["spec", "show", "auth#login"], cwd=tree1, state_dir=sdir, check=True).stdout
            assert "History:" in shown_txt and "docs(spec): apply specification for add-auth" in shown_txt
            assert "Archive:" not in shown_txt

            # Task 2: missing spec.md + legacy `Gate: small` line ignored gracefully -> compiles, approves, and reviews cleanly!
            t2 = json.loads(run_cli(["task", "start", "no-spec", "--goal", "Refactor helper", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree2, tdir2 = Path(t2["worktree"]), Path(t2["task_dir"])
            complete_clarify(result="Refactor greet.", cwd=tree2, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree2, state_dir=sdir, check=True)
            run_cli(["plan", "start"], cwd=tree2, state_dir=sdir, check=True)
            assert not (tdir2 / "spec.md").exists()
            write_run_contract(tdir2, phase_checks={1: ["test -f src/app.py"]})
            (tdir2 / "plan.md").write_text("# Refactor\n\nGate: small\n\n## Phases\n\n### Phase 1: Helper\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Greeting works — you check\n", encoding="utf-8")
            (tdir2 / "summary.md").write_text("Refactor src/app.py.\n", encoding="utf-8")
            run_cli(["plan", "compile"], cwd=tree2, state_dir=sdir, check=True)
            satisfy_baseline(cwd=tree2, state_dir=sdir)
            rev_t2 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree2, state_dir=sdir, check=True).stdout)["revision"]
            app_t2 = json.loads(run_cli(["plan", "approve", "--revision", rev_t2, "--by", "Oleg", "--words", "go", "--json"], cwd=tree2, state_dir=sdir, check=True).stdout)
            assert app_t2["spec"]["none"] is True and app_t2["spec"]["status"] == "approved" and app_t2["stage"] == "build"
            run_cli(["build", "phase", "start", "1"], cwd=tree2, state_dir=sdir, check=True)
            (tree2 / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=tree2)
            git_run(["commit", "-m", "refactor: greet"], cwd=tree2)
            sha2 = git_run(["rev-parse", "HEAD"], cwd=tree2)
            run_cli(["build", "phase", "report", "1", "--became", "Refactored", "--commit", sha2, "--check", "test -f src/app.py", "passed"], cwd=tree2, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree2, state_dir=sdir, check=True)
            rev_st2 = json.loads(run_cli(["review", "start", "--json"], cwd=tree2, state_dir=sdir, check=True).stdout)
            assert rev_st2["id"] == 1 and "gate_level" not in rev_st2, rev_st2

            # Task 3: explicit `## Spec\nnone` spec.md works cleanly
            t3 = json.loads(run_cli(["task", "start", "none-spec", "--goal", "Docs tweak", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree3, tdir3 = Path(t3["worktree"]), Path(t3["task_dir"])
            complete_clarify(result="Clarify the README.", cwd=tree3, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree3, state_dir=sdir, check=True)
            (tdir3 / "spec.md").write_text("# Docs tweak\n\n## Why\nNo rule changes.\n\n## Spec\nnone\n", encoding="utf-8")
            write_run_contract(tdir3, phase_checks={1: ["test -f README.md"]})
            (tdir3 / "plan.md").write_text("# Docs tweak\n\n## Phases\n\n### Phase 1: Docs\nTerritory: README.md\nWaits: none\n\n## Done\n\n1. README updated — you check\n", encoding="utf-8")
            (tdir3 / "summary.md").write_text("Update README.\n", encoding="utf-8")
            run_cli(["plan", "compile"], cwd=tree3, state_dir=sdir, check=True)
            satisfy_baseline(cwd=tree3, state_dir=sdir)
            rev_t3 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree3, state_dir=sdir, check=True).stdout)["revision"]
            app_t3 = json.loads(run_cli(["plan", "approve", "--revision", rev_t3, "--by", "Oleg", "--words", "go", "--json"], cwd=tree3, state_dir=sdir, check=True).stdout)
            assert app_t3["spec"]["none"] is True and app_t3["spec"]["status"] == "approved" and app_t3["stage"] == "build"

            # Task 4: untouched SPEC_DRAFT_TEMPLATE placeholder flows cleanly through spec check, plan compile/review/approve, and review start
            t4 = json.loads(run_cli(["task", "start", "tpl-spec", "--goal", "Template placeholder", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree4, tdir4 = Path(t4["worktree"]), Path(t4["task_dir"])
            complete_clarify(result="Update the sample app.", cwd=tree4, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree4, state_dir=sdir, check=True)
            run_cli(["spec", "start"], cwd=tree4, state_dir=sdir, check=True)
            sc4 = json.loads(run_cli(["spec", "check", "--json"], cwd=tree4, state_dir=sdir, check=True).stdout)
            assert sc4["none"] is True and sc4["entry_count"] == 0, sc4
            write_run_contract(tdir4, phase_checks={1: ["test -f src/app.py"]})
            (tdir4 / "plan.md").write_text("# Template\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Ok — you check\n", encoding="utf-8")
            (tdir4 / "summary.md").write_text("Template summary.\n", encoding="utf-8")
            run_cli(["plan", "compile"], cwd=tree4, state_dir=sdir, check=True)
            satisfy_baseline(cwd=tree4, state_dir=sdir)
            rev_t4 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree4, state_dir=sdir, check=True).stdout)["revision"]
            app_t4 = json.loads(run_cli(["plan", "approve", "--revision", rev_t4, "--by", "Oleg", "--words", "go", "--json"], cwd=tree4, state_dir=sdir, check=True).stdout)
            assert app_t4["spec"]["none"] is True and app_t4["stage"] == "build"
            run_cli(["build", "phase", "start", "1"], cwd=tree4, state_dir=sdir, check=True)
            (tree4 / "src" / "app.py").write_text("def greet():\n    return 'tpl'\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=tree4)
            git_run(["commit", "-m", "feat: tpl"], cwd=tree4)
            sha4 = git_run(["rev-parse", "HEAD"], cwd=tree4)
            run_cli(["build", "phase", "report", "1", "--became", "Updated", "--commit", sha4, "--check", "test -f src/app.py", "passed"], cwd=tree4, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree4, state_dir=sdir, check=True)
            run_cli(["review", "start"], cwd=tree4, state_dir=sdir, check=True)

            # Task 5: bare `none` spec.md flows cleanly through spec check, plan compile/review/approve, and review start
            t5 = json.loads(run_cli(["task", "start", "bare-none", "--goal", "Bare none spec", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree5, tdir5 = Path(t5["worktree"]), Path(t5["task_dir"])
            complete_clarify(result="Update the sample app.", cwd=tree5, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree5, state_dir=sdir, check=True)
            (tdir5 / "spec.md").write_text("none\n", encoding="utf-8")
            sc5 = json.loads(run_cli(["spec", "check", "--json"], cwd=tree5, state_dir=sdir, check=True).stdout)
            assert sc5["none"] is True and sc5["entry_count"] == 0, sc5
            write_run_contract(tdir5, phase_checks={1: ["test -f src/app.py"]})
            (tdir5 / "plan.md").write_text("# Bare None\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Ok — you check\n", encoding="utf-8")
            (tdir5 / "summary.md").write_text("Bare none summary.\n", encoding="utf-8")
            run_cli(["plan", "compile"], cwd=tree5, state_dir=sdir, check=True)
            satisfy_baseline(cwd=tree5, state_dir=sdir)
            rev_t5 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree5, state_dir=sdir, check=True).stdout)["revision"]
            app_t5 = json.loads(run_cli(["plan", "approve", "--revision", rev_t5, "--by", "Oleg", "--words", "go", "--json"], cwd=tree5, state_dir=sdir, check=True).stdout)
            assert app_t5["spec"]["none"] is True and app_t5["stage"] == "build"
            run_cli(["build", "phase", "start", "1"], cwd=tree5, state_dir=sdir, check=True)
            (tree5 / "src" / "app.py").write_text("def greet():\n    return 'bare'\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=tree5)
            git_run(["commit", "-m", "feat: bare"], cwd=tree5)
            sha5 = git_run(["rev-parse", "HEAD"], cwd=tree5)
            run_cli(["build", "phase", "report", "1", "--became", "Updated", "--commit", sha5, "--check", "test -f src/app.py", "passed"], cwd=tree5, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree5, state_dir=sdir, check=True)
            run_cli(["review", "start"], cwd=tree5, state_dir=sdir, check=True)

            # Post-applied_commit spec drift guard in plan compile, plan review, AND plan approve during `build`
            tref1 = resolve_task_ref(task_id="add-auth", cwd=tree1)
            with mutate_state(tref1) as st1:
                st1["stage"] = "build"
            (tdir1 / "spec.md").write_text(
                "# Auth\n\n## Why\nDrifted after apply.\n\n## Spec\n+ auth#login\nAbout: Authentication rules\nRequire password.\nWhy: Protect accounts.\nDone: Invalid password rejected.\n",
                encoding="utf-8",
            )
            for cmd in (
                ["plan", "compile"],
                ["plan", "review"],
                ["plan", "approve", "--revision", rev2, "--by", "Oleg", "--words", "go"],
            ):
                dr = run_cli(cmd, cwd=tree1, state_dir=sdir)
                assert dr.returncode != 0 and "spec-drifted" in dr.stderr, f"expected spec-drifted for {cmd}: {dr.stderr}"

            # Regression (Decision #1): spec.md edited from `spec start` template with real rule appended MUST NEVER silently become none!
            t6 = json.loads(run_cli(["task", "start", "spec-loss-guard", "--goal", "Guard spec loss", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree6, tdir6 = Path(t6["worktree"]), Path(t6["task_dir"])
            complete_clarify(result="Guard the spec draft.", cwd=tree6, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree6, state_dir=sdir, check=True)
            run_cli(["spec", "start"], cwd=tree6, state_dir=sdir, check=True)
            write_run_contract(tdir6, phase_checks={1: ["test -f src/app.py"]})
            (tdir6 / "plan.md").write_text("# Guard Spec\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Ok — you check\n", encoding="utf-8")
            (tdir6 / "summary.md").write_text("Guard spec summary.\n", encoding="utf-8")

            # 1. Strictly untouched `spec start` template -> none=True, entry_count=0
            comp_untouched = json.loads(run_cli(["plan", "compile", "--json"], cwd=tree6, state_dir=sdir, check=True).stdout)
            assert comp_untouched["spec_none"] is True and comp_untouched["spec_entries"] == 0, comp_untouched

            # 2. Appending a real rule while keeping template comment + example-area#rule-name -> MUST FAIL bad-spec (NOT silently none!)
            orig_tmpl = (tdir6 / "spec.md").read_text(encoding="utf-8")
            (tdir6 / "spec.md").write_text(
                orig_tmpl
                + "\n+ billing#invoice\nAbout: Billing rules\nEmit PDF invoices.\nWhy: Legal requirement.\nDone: Invoice PDF downloads cleanly.\n",
                encoding="utf-8",
            )
            mixed_chk = run_cli(["spec", "check"], cwd=tree6, state_dir=sdir)
            assert mixed_chk.returncode != 0 and "bad-spec" in mixed_chk.stderr, mixed_chk.stderr
            mixed_comp = run_cli(["plan", "compile"], cwd=tree6, state_dir=sdir)
            assert mixed_comp.returncode != 0 and "bad-spec" in mixed_comp.stderr, mixed_comp.stderr

            # 3. Removing HTML comment while leaving `+ example-area#rule-name` -> MUST FAIL bad-spec (placeholder rejected!)
            no_comment = "\n".join(ln for ln in (tdir6 / "spec.md").read_text(encoding="utf-8").splitlines() if not ln.startswith("<!--")) + "\n"
            (tdir6 / "spec.md").write_text(no_comment, encoding="utf-8")
            placeholder_entry_chk = run_cli(["plan", "compile"], cwd=tree6, state_dir=sdir)
            assert placeholder_entry_chk.returncode != 0 and "example-area#rule-name" in placeholder_entry_chk.stderr, placeholder_entry_chk.stderr

            # 4. Removing the placeholder block leaves only the real rule -> recognized as none=False, entry_count=1!
            (tdir6 / "spec.md").write_text(
                "# Guard Spec\n\n## Why\nBilling compliance.\n\n## Spec\n"
                "+ billing#invoice\nAbout: Billing rules\nEmit PDF invoices.\nWhy: Legal requirement.\nDone: Invoice PDF downloads cleanly.\n",
                encoding="utf-8",
            )
            comp_real = json.loads(run_cli(["plan", "compile", "--json"], cwd=tree6, state_dir=sdir, check=True).stdout)
            assert comp_real["spec_none"] is False and comp_real["spec_entries"] == 1, comp_real

    def test_spec_remove_rule_and_git_history_without_archive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)

            # Seed committed live rules in docs/spec/ without any archive directory
            spec_root = repo / "docs" / "spec"
            spec_root.mkdir(parents=True, exist_ok=True)
            (spec_root / "auth.md").write_text(
                "# Auth\n\n"
                "About: Authentication rules\n\n"
                "## login\n\n"
                "Require password.\n"
                "Why: Protect accounts.\n"
                "Done: Invalid password rejected.\n\n"
                "## legacy-pin\n\n"
                "Allow 4-digit PIN.\n"
                "Why: Legacy mobile support.\n"
                "Done: 4-digit PIN logs in.\n",
                encoding="utf-8",
            )
            (spec_root / "temp.md").write_text(
                "# Temp\n\n"
                "About: Temporary area\n\n"
                "## only-rule\n\n"
                "Temporary rule.\n"
                "Why: Transitional constraint.\n"
                "Done: Temporary behavior holds.\n",
                encoding="utf-8",
            )
            (spec_root / "README.md").write_text(
                "# Product Specification\n\n"
                "- [auth](auth.md) (2 rules) — Authentication rules\n"
                "- [temp](temp.md) (1 rule) — Temporary area\n",
                encoding="utf-8",
            )
            git_run(["add", "docs/spec"], cwd=repo)
            git_run(["commit", "-m", "docs(spec): seed auth and temp rules"], cwd=repo)
            onboard_repo(repo, state_dir=sdir)

            # Task removes one rule from auth and the sole rule from temp
            t = json.loads(run_cli(["task", "start", "drop-legacy", "--goal", "Remove legacy PIN and temp area", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree, tdir = Path(t["worktree"]), Path(t["task_dir"])
            complete_clarify(result="Drop legacy PIN and temporary area.", cwd=tree, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree, state_dir=sdir, check=True)
            (tdir / "spec.md").write_text(
                "# Drop Legacy\n\n"
                "## Why\n"
                "Retire insecure PIN login and completed migration rule.\n\n"
                "## Spec\n"
                "- auth#legacy-pin\n"
                "Why: 4-digit PINs are retired.\n\n"
                "- temp#only-rule\n"
                "Why: Temporary constraint is no longer needed.\n",
                encoding="utf-8",
            )
            write_run_contract(tdir, phase_checks={1: ["test -f src/app.py"]})
            (tdir / "plan.md").write_text(
                "# Drop Legacy\n\n## Phases\n\n### Phase 1: Cleanup\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Legacy PIN removed — you check\n",
                encoding="utf-8",
            )
            (tdir / "summary.md").write_text("Remove legacy PIN.\n", encoding="utf-8")
            run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
            satisfy_baseline(cwd=tree, state_dir=sdir)
            rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree, state_dir=sdir, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree, state_dir=sdir, check=True)
            (tree / "src" / "app.py").write_text("def greet():\n    return 'clean'\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=tree)
            git_run(["commit", "-m", "refactor: drop legacy pin"], cwd=tree)
            sha = git_run(["rev-parse", "HEAD"], cwd=tree)
            run_cli(["build", "phase", "report", "1", "--became", "Removed legacy pin", "--commit", sha, "--check", "test -f src/app.py", "passed"], cwd=tree, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=sdir, check=True)
            run_cli(["review", "start"], cwd=tree, state_dir=sdir, check=True)

            # Verify clean removal without archive directory
            assert not (tree / "docs" / "spec" / "archive").exists()
            assert not (tree / "docs" / "spec" / "temp.md").exists()
            auth_text = (tree / "docs" / "spec" / "auth.md").read_text(encoding="utf-8")
            assert "## login" in auth_text and "## legacy-pin" not in auth_text
            assert git_run(["status", "--porcelain"], cwd=tree) == ""

            # Explicit `runweld spec apply` in review stage also creates no archive
            applied = json.loads(run_cli(["spec", "apply", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert applied["applied"] is True
            assert all("archive" not in f for f in applied["files"]), applied
            assert not (tree / "docs" / "spec" / "archive").exists()

            # Removed rule is gone; surviving rule shows real Git commit history
            missing = run_cli(["spec", "show", "auth#legacy-pin"], cwd=tree, state_dir=sdir)
            assert missing.returncode != 0 and "no-rule" in missing.stderr
            shown = json.loads(run_cli(["spec", "show", "auth#login", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
            assert "archive" not in shown
            assert shown["history"] and "docs(spec): seed auth and temp rules" in shown["history"][0], shown

            # Non-git directory falls back cleanly to empty history
            non_git = tmp / "plain_dir"
            (non_git / "docs" / "spec").mkdir(parents=True)
            (non_git / "docs" / "spec" / "demo.md").write_text(
                "# Demo\n\nAbout: Demo area\n\n## rule-a\n\nRule body.\nWhy: Reason.\nDone: Scenario.\n",
                encoding="utf-8",
            )
            plain_shown = show_spec(non_git, "demo#rule-a")
            assert plain_shown["history"] == []
            assert "archive" not in plain_shown


if __name__ == "__main__":
    unittest.main()
