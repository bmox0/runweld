from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from runweld.state.store import load_state, read_task_run_toml, resolve_task_ref
from cli_helpers import (
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    stop_test_runtime,
    verification_steps,
    write_run_contract,
)


class RailsTest(unittest.TestCase):
    def test_rails(self) -> None:
        with tempfile.TemporaryDirectory() as td, ExitStack() as cleanup:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            cleanup.callback(stop_test_runtime, repo, sdir)
            cleanup.callback(run_cli, ["stop", "fix-greet"], cwd=repo, state_dir=sdir, check=False)
            cleanup.callback(run_cli, ["stop", "feat-search"], cwd=repo, state_dir=sdir, check=False)
            fdir = onboard_repo(repo, state_dir=sdir)
            (fdir / "projects" / "project" / "AGENTS.md").write_text("# Project agent rules\n", encoding="utf-8")

            # Launch 2 parallel tasks (Task A: feature, Task B: bug with merge-request finish)
            a = json.loads(run_cli(["task", "start", "feat-search", "--goal", "Add search", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            b = json.loads(run_cli(["task", "start", "fix-greet", "--goal", "Fix greet", "--bug", "--finish-how", "merge-request", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            tree_a, tdir_a = Path(a["worktree"]), Path(a["task_dir"])
            tree_b, tdir_b = Path(b["worktree"]), Path(b["task_dir"])
            assert not tree_a.is_relative_to(repo) and not tree_b.is_relative_to(repo)
            assert git_run(["status", "--porcelain"], cwd=repo) == ""

            # Root next lists both parallel tasks
            rn = json.loads(run_cli(["next", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert {t["id"] for t in rn["tasks"]} == {"feat-search", "fix-greet"}

            # --- TAB A: full rails including review finding + fix + combined judge round+question + hybrid land + ff-only merge + cleanup_pending ---
            complete_clarify(result="Match search queries case-insensitively.", cwd=tree_a, state_dir=sdir)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "Backend only"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["spec", "start"], cwd=tree_a, state_dir=sdir, check=True)
            spec_draft = tdir_a / "spec-draft.md"
            spec_draft.write_text(
                "# Search\n\n## Why\nFast lookup.\n\n## Spec\n+ search#basic\nAbout: Search rules\nCase-insensitive match.\nWhy: Predictable UX.\nDone: 'hi' matches 'Hi'.\n",
                encoding="utf-8",
            )
            (tdir_a / "spec.md").unlink()
            (tdir_a / "spec.md").symlink_to(spec_draft.name)
            run_cli(["spec", "check"], cwd=tree_a, state_dir=sdir, check=True)

            run_cli(["plan", "start"], cwd=tree_a, state_dir=sdir, check=True)
            plan_draft = tdir_a / "plan-draft.md"
            plan_draft.write_text(
                "# Add search\n\n## Phases\n\n### Phase 1: Search\nTerritory: src/search.py\nWaits: none\n\n## Done\n\n1. Search finds matches\n",
                encoding="utf-8",
            )
            (tdir_a / "plan.md").unlink()
            (tdir_a / "plan.md").symlink_to(plan_draft.name)
            write_run_contract(tdir_a, phase_checks={1: ["test -f src/search.py"]}, verification={1: {
                "setup": "Use the fixture search module and seed matching text 'Hi'",
                "action": "Import src.search and run the search",
                "interactions": ["Query for 'hi' with different letter case"],
                "expected": "The search returns the matching text 'Hi'",
                "cleanup": "Discard the in-memory fixture data",
                "needs": [], "mocks": [],
            }})
            run_cli(["plan", "compile"], cwd=tree_a, state_dir=sdir, check=True)
            (tdir_a / "summary.md").write_text("Implement search in `src/search.py`.\n", encoding="utf-8")
            satisfy_baseline(cwd=tree_a, state_dir=sdir)
            result = run_cli(["next", "--json"], cwd=tree_a, state_dir=sdir)
            assert result.returncode == 0 and any(act.get("checkpoint") == "plan-approval" for act in json.loads(result.stdout)["actions"]), (
                "D12: a compiled linked plan still routes to approval", result.stderr, result.stdout)
            tref_a = resolve_task_ref(cwd=tree_a)
            assert load_state(tref_a)["id"] == "feat-search"
            relative_task_dir = Path(os.path.relpath(tdir_a))
            assert read_task_run_toml(relative_task_dir)[1] == relative_task_dir / "run.toml"
            rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "Go"], cwd=tree_a, state_dir=sdir, check=True)

            run_cli(["build", "phase", "start", "1"], cwd=tree_a, state_dir=sdir, check=True)
            (tree_a / "src" / "search.py").write_text("def search(q, xs): return [x for x in xs if q in x]\n", encoding="utf-8")
            git_run(["add", "src/search.py"], cwd=tree_a)
            git_run(["commit", "-m", "feat: search"], cwd=tree_a)
            sha1 = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["build", "phase", "report", "1", "--became", "Added search", "--commit", sha1, "--check", "test -f src/search.py", "passed"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree_a, state_dir=sdir, check=True)

            # Review cycle 1: defect found -> fix loop -> re-verify
            cyc = json.loads(run_cli(["review", "start", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            h1 = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", h1], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", h1], cwd=tree_a, state_dir=sdir, check=True)
            rb = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            run_cli(["review", "finding", "--assignment", rb["assignment"], "--range", rb["range"], "--kind", "defect", "--where", "src/search.py:1", "--text", "Case-sensitive bug"], cwd=tree_a, state_dir=sdir, check=True)
            fix_early1 = run_cli(["review", "fix", "start"], cwd=tree_a, state_dir=sdir)
            assert fix_early1.returncode != 0 and "review-missing" in fix_early1.stderr, fix_early1.stderr
            run_cli(["review", "complete", "--assignment", rb["assignment"], "--range", rb["range"]], cwd=tree_a, state_dir=sdir, check=True)
            # Judge still strictly requires E2E verification, while `review fix start` can fix code defects before expensive E2E runs.
            judge_early = run_cli(["judge", "brief"], cwd=tree_a, state_dir=sdir)
            assert judge_early.returncode != 0 and "verify-missing" in judge_early.stderr, judge_early.stderr

            run_cli(["review", "fix", "start"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["review", "fix", "brief"], cwd=tree_a, state_dir=sdir, check=True)
            (tree_a / "src" / "search.py").write_text("def search(q, xs): return [x for x in xs if q.lower() in x.lower()]\n", encoding="utf-8")
            git_run(["add", "src/search.py"], cwd=tree_a)
            git_run(["commit", "-m", "fix: case insensitive"], cwd=tree_a)
            h2 = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["review", "fix", "report", "--became", "Made case-insensitive", "--commit", h2], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["review", "fix", "done"], cwd=tree_a, state_dir=sdir, check=True)

            run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", h2], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", h2], cwd=tree_a, state_dir=sdir, check=True)
            rb2 = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            run_cli(["review", "complete", "--assignment", rb2["assignment"], "--range", rb2["range"]], cwd=tree_a, state_dir=sdir, check=True)

            def record_search_verification(cycle, head):
                matches = subprocess.check_output(
                    [sys.executable, "-B", "-c", "from src.search import search; print(search('hi', ['Hi', 'bye']))"],
                    cwd=tree_a, text=True,
                )
                assert matches.strip() == "['Hi']", matches
                cap = tdir_a / "artifacts" / f"done1-{head[:12]}.txt"
                cap.write_text(f"Search on {head} returned {matches}", encoding="utf-8")
                steps = verification_steps(tdir_a, 1, run=load_state(tref_a)["run"], capture=cap)
                run_cli(["review", "verify", "result", "--cycle", str(cycle), "--head", head,
                         "--case", "1", "--steps-json", json.dumps(steps)], cwd=tree_a, state_dir=sdir, check=True)

            record_search_verification(cyc["id"], h2)

            run_cli(["judge", "brief"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(
                ["judge", "verdict", "round", "--report", "Guard empty query", "--predicted", "round", "--engine", "gpt-5", "--note", "Empty query returns []", "bug", "--question", "Sort results?"],
                cwd=tree_a, state_dir=sdir, check=True,
            )
            run_cli(["build", "round", "start"], cwd=tree_a, state_dir=sdir, check=True)
            (tree_a / "src" / "search.py").write_text("def search(q, xs): return [] if not q else [x for x in xs if q.lower() in x.lower()]\n", encoding="utf-8")
            git_run(["add", "src/search.py"], cwd=tree_a)
            git_run(["commit", "-m", "fix: empty query"], cwd=tree_a)
            h3 = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["build", "round", "report", "--became", "Guarded empty query", "--commit", h3], cwd=tree_a, state_dir=sdir, check=True)
            c2 = json.loads(run_cli(["build", "round", "done", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)

            run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", h3], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", h3], cwd=tree_a, state_dir=sdir, check=True)
            rb3 = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            run_cli(["review", "complete", "--assignment", rb3["assignment"], "--range", rb3["range"]], cwd=tree_a, state_dir=sdir, check=True)
            record_search_verification(c2["cycle"], h3)

            assert "question-unanswered" in run_cli(["judge", "verdict", "pass", "--report", "nope"], cwd=tree_a, state_dir=sdir).stderr
            run_cli(["judge", "answer", "--text", "Keep original order"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["judge", "brief"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["judge", "verdict", "pass", "--report", "Ship it", "--retro", "no", "--changes-json", json.dumps([{"behavior": "Implemented search with empty-query guard", "plan_ref": "Phase 1"}])], cwd=tree_a, state_dir=sdir, check=True)

            (tree_a / "src" / "unjudged.py").write_text("# unjudged\n", encoding="utf-8")
            git_run(["add", "src/unjudged.py"], cwd=tree_a)
            git_run(["commit", "-m", "chore: unjudged commit"], cwd=tree_a)
            bad_bak = run_cli(["judge", "land", "backup"], cwd=tree_a, state_dir=sdir)
            assert bad_bak.returncode != 0 and "verdict-head-mismatch" in bad_bak.stderr, bad_bak.stderr
            git_run(["reset", "--hard", h3], cwd=tree_a)

            run_cli(["judge", "land", "backup"], cwd=tree_a, state_dir=sdir, check=True)
            for action in (["verify"], ["accept-diff", "--note", "retained history"]):
                missing_land = run_cli(["judge", "land", *action], cwd=tree_a, state_dir=sdir)
                assert "land-not-recorded" in missing_land.stderr, ("land#checked-tree", missing_land)
            (tree_a / "src" / "search.py").write_text("# accidental edit\n", encoding="utf-8")
            git_run(["add", "src/search.py"], cwd=tree_a)
            git_run(["commit", "-m", "oops"], cwd=tree_a)
            changed_head = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["judge", "land", "record", "--head", changed_head, "--summary", "Retained working history for inspection"], cwd=tree_a, state_dir=sdir, check=True)
            mismatch = run_cli(["judge", "land", "verify"], cwd=tree_a, state_dir=sdir)
            assert "land-tree-mismatch" in mismatch.stderr and "src/search.py" in mismatch.stderr, mismatch
            run_cli(["judge", "land", "accept-diff", "--note", "The generated search stub is intentional."], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["human-gate", "page", "write", "--guide", "Inspect search"], cwd=tree_a, state_dir=sdir, check=True)
            exception_guide = run_cli(["human-gate", "page", "show"], cwd=tree_a, state_dir=sdir, check=True)
            assert "The generated search stub is intentional." in exception_guide.stdout
            run_cli(["judge", "land", "revert"], cwd=tree_a, state_dir=sdir, check=True)
            git_run(["reset", "--soft", a["base"]], cwd=tree_a)
            git_run(["commit", "-m", "feat: add search with spec"], cwd=tree_a)
            landed_a = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["judge", "land", "record", "--head", landed_a], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["judge", "land", "verify"], cwd=tree_a, state_dir=sdir, check=True)

            hg_note = json.loads(run_cli(["human-gate", "note", "add", "--text", "Trim query whitespace", "--cause", "bug", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            run_cli(["build", "round", "start"], cwd=tree_a, state_dir=sdir, check=True)
            (tree_a / "src" / "search.py").write_text("def search(q, xs): q = q.strip(); return [] if not q else [x for x in xs if q.lower() in x.lower()]\n", encoding="utf-8")
            git_run(["add", "src/search.py"], cwd=tree_a)
            git_run(["commit", "-m", "fix: trim whitespace"], cwd=tree_a)
            h4 = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            run_cli(["build", "round", "report", "--became", "Trimmed query whitespace", "--commit", h4], cwd=tree_a, state_dir=sdir, check=True)
            missing_source = run_cli(["build", "round", "done"], cwd=tree_a, state_dir=sdir)
            assert "missing-note-source" in missing_source.stderr, ("build#round-authorship", missing_source)
            unrelated = json.loads(run_cli(["human-gate", "note", "add", "--cause", "bug", "--text", "Later question", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            other_source = run_cli(["human-gate", "note", "edit", str(unrelated["n"]), "--source", "P1"], cwd=tree_a, state_dir=sdir)
            assert "note-outside-round" in other_source.stderr, other_source
            run_cli(["human-gate", "note", "edit", str(hg_note["n"]), "--source", "P1"], cwd=tree_a, state_dir=sdir, check=True)
            c3 = json.loads(run_cli(["build", "round", "done", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            state_a = load_state(resolve_task_ref(cwd=tree_a, task_id=a["id"]))
            assert [(n["status"], n["source"]) for n in state_a["notes"] if n["n"] in (hg_note["n"], unrelated["n"])] == [
                ("resolved", "P1"), ("open", None),
            ]
            run_cli(["human-gate", "note", "drop", str(unrelated["n"])], cwd=tree_a, state_dir=sdir, check=True)

            run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", h4], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", h4], cwd=tree_a, state_dir=sdir, check=True)
            rb4 = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            run_cli(["review", "complete", "--assignment", rb4["assignment"], "--range", rb4["range"]], cwd=tree_a, state_dir=sdir, check=True)
            record_search_verification(c3["cycle"], h4)
            run_cli(["judge", "brief"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["judge", "verdict", "pass", "--report", "Ship trimmed search", "--retro", "no", "--changes-json", json.dumps([{"behavior": "Trimmed query whitespace", "plan_ref": "Round 2"}])], cwd=tree_a, state_dir=sdir, check=True)

            nxt_c3_txt = run_cli(["next", "feat-search"], cwd=repo, state_dir=sdir, check=True)
            assert "judge land backup" in nxt_c3_txt.stdout and "judge land verify" not in nxt_c3_txt.stdout, nxt_c3_txt.stdout
            nxt_c3_json = json.loads(run_cli(["next", "feat-search", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert any("judge land backup" in act.get("command", "") for act in nxt_c3_json["actions"])
            assert not any("judge land verify" in act.get("command", "") for act in nxt_c3_json["actions"])
            stale_ver = run_cli(["judge", "land", "verify"], cwd=tree_a, state_dir=sdir)
            assert stale_ver.returncode != 0 and "no-backup" in stale_ver.stderr, stale_ver.stderr
            run_cli(["judge", "land", "backup"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["judge", "land", "record", "--head", h4, "--summary", "Retained separate feature and whitespace fix commits"], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["judge", "land", "verify"], cwd=tree_a, state_dir=sdir, check=True)

            # Human gate + finish with disposable __pycache__ + managed AGENTS.md symlink + unknown ignored file
            run_cli(["human-gate", "page", "write", "--guide", "Check search."], cwd=tree_a, state_dir=sdir, check=True)
            run_cli(["human-gate", "accept", "--by", "Oleg", "--words", "Accepted"], cwd=tree_a, state_dir=sdir, check=True)
            exclude_path = repo / ".git" / "info" / "exclude"
            exclude_path.write_text(exclude_path.read_text(encoding="utf-8") + "\n*.scratch\n__pycache__/\n*.pyc\n", encoding="utf-8")
            pycache_file = tree_a / "src" / "__pycache__" / "search.cpython-314.pyc"
            pycache_file.parent.mkdir(parents=True, exist_ok=True)
            pycache_file.write_bytes(b"\x00\x01")
            leftover = tree_a / "keep.scratch"
            leftover.write_text("temp\n", encoding="utf-8")
            fin_a = json.loads(run_cli(["finish", "apply", "--json"], cwd=tree_a, state_dir=sdir, check=True).stdout)
            # Managed AGENTS.md symlink and __pycache__ are cleaned; ONLY keep.scratch blocks cleanup!
            assert fin_a["status"] == "merged" and fin_a["cleanup_pending"] == ["keep.scratch"], fin_a
            assert tree_a.is_dir()
            nxt_pend_txt = run_cli(["next", "feat-search"], cwd=repo, state_dir=sdir, check=True)
            assert "finish cleanup" in nxt_pend_txt.stdout, nxt_pend_txt.stdout
            nxt_pend_json = json.loads(run_cli(["next", "feat-search", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert nxt_pend_json["status"] == "merged" and nxt_pend_json["worktree"] and nxt_pend_json["task_dir"] and nxt_pend_json["branch"]
            assert any("finish cleanup" in act.get("command", "") for act in nxt_pend_json["actions"])
            leftover.unlink()
            clean_a = json.loads(run_cli(["finish", "cleanup", "feat-search", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert not tree_a.exists()
            assert clean_a["deleted_branch"] is True
            assert "backup/runweld/feat-search-1" in clean_a["deleted_backups"]
            assert "backup/runweld/feat-search-2" in clean_a["deleted_backups"]
            branches = git_run(["branch", "--list"], cwd=repo)
            assert "runweld/feat-search" not in branches and "backup/runweld/feat-search-1" not in branches and "backup/runweld/feat-search-2" not in branches
            nxt_done_txt = run_cli(["next", "feat-search"], cwd=repo, state_dir=sdir, check=True)
            assert "feat-search" in nxt_done_txt.stdout and "merged" in nxt_done_txt.stdout
            nxt_done_json = json.loads(run_cli(["next", "feat-search", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert nxt_done_json["status"] == "merged" and nxt_done_json["actions"] == []

            # --- TAB B: bug branch + merge-request finish (`link` + `confirm`) ---
            run_cli(["clarify", "bug", "start"], cwd=tree_b, state_dir=sdir, check=True)
            red = tdir_b / "artifacts" / "red.patch"
            red.write_text("diff\n", encoding="utf-8")
            run_cli(["clarify", "bug", "done", "--result", "wrong greeting", "--command", "scripts/test", "--artifact", str(red), "--by", "Oleg", "--words", "confirmed bug"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["plan", "start"], cwd=tree_b, state_dir=sdir, check=True)
            (tdir_b / "plan.md").write_text("# Fix greet\n\n## Phases\n\n### Phase 1: Fix\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Greet returns hello — you check\n", encoding="utf-8")
            write_run_contract(tdir_b, phase_checks={1: ["test -f src/app.py"]})
            run_cli(["plan", "compile"], cwd=tree_b, state_dir=sdir, check=True)
            (tdir_b / "summary.md").write_text("Fix greet in src/app.py.\n", encoding="utf-8")
            rev_b = json.loads(run_cli(["plan", "review", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout)["revision"]
            satisfy_baseline(cwd=tree_b, state_dir=sdir)
            run_cli(["plan", "approve", "--revision", rev_b, "--by", "Oleg", "--words", "ok"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree_b, state_dir=sdir, check=True)
            (tree_b / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=tree_b)
            git_run(["commit", "-m", "fix: greet"], cwd=tree_b)
            hb = git_run(["rev-parse", "HEAD"], cwd=tree_b)
            run_cli(["build", "phase", "report", "1", "--became", "Fixed greet", "--commit", hb, "--check", "test -f src/app.py", "passed"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["review", "start"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", hb], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", hb], cwd=tree_b, state_dir=sdir, check=True)
            rbb = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout)
            run_cli(["review", "complete", "--assignment", rbb["assignment"], "--range", rbb["range"]], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["judge", "brief"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["judge", "verdict", "pass", "--report", "Clean bugfix", "--predicted", "pass", "--engine", "gpt-5", "--retro", "no", "--changes-json", json.dumps([{"behavior": "Fixed greet() return value", "plan_ref": "Phase 1"}])], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["judge", "land", "backup"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["judge", "land", "record", "--head", hb], cwd=tree_b, state_dir=sdir, check=True)
            git_run(["commit", "--allow-empty", "-m", "Unrecorded commit with identical tree"], cwd=tree_b)
            for action in (["verify"], ["accept-diff", "--note", "Unrecorded commit"]):
                stale_landing = run_cli(["judge", "land", *action], cwd=tree_b, state_dir=sdir)
                assert "land-not-recorded" in stale_landing.stderr, stale_landing
            git_run(["reset", "--hard", hb], cwd=tree_b)
            run_cli(["judge", "land", "verify"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["human-gate", "page", "write", "--guide", "Check greet", "--message", "fix: greet returns hello"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["human-gate", "accept", "--by", "Oleg", "--words", "ok"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["finish", "apply"], cwd=tree_b, state_dir=sdir, check=True)
            run_cli(["finish", "link", "https://github.com/example/repo/pull/42"], cwd=tree_b, state_dir=sdir, check=True)
            fin_b = json.loads(run_cli(["finish", "confirm", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout)
            assert fin_b["status"] == "merged" and not tree_b.exists()

            # Final zero-footprint check on target repo
            assert not (repo / "runweld.lock").exists()
            assert not (repo / ".runweld").exists()
            assert not (repo / "AGENTS.md").exists()

            # Stop background execution daemon started by finish apply/confirm before temp dir cleanup
            run_cli(["stop", "feat-search"], cwd=repo, state_dir=sdir, check=False)
            run_cli(["stop", "fix-greet"], cwd=repo, state_dir=sdir, check=False)
            run_cli(["daemon", "stop"], cwd=repo, state_dir=sdir, check=False)


if __name__ == "__main__":
    unittest.main()
