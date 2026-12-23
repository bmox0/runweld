"""Tests for engine integrity: check recovery, page revision binding, live worker recovery, merge-request guards, update, and UI independence."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request

from runweld.cli.commands.base import cmd_update
from runweld.cli.commands.build_review import checks_satisfied
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import queue_run_notice
from runweld.errors import RunweldError
from runweld.guides.loader import load_topic_guide
from runweld.spec.engine import parse_spec_draft
from runweld.state import db
from runweld.state.schema import FINDING_KINDS
from runweld.state.store import _normalize_run_dict, load_state
from runweld.ui.server import create_ui_server
from runweld.ui.snapshot import build_global_snapshot
from cli_helpers import (
    REPO_ROOT,
    complete_clarify,
    git_run,
    make_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


def git(cwd: Path, *args: str) -> str:
    return git_run(list(args), cwd=cwd)


def write_fake_codex(path: Path, script_body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + script_body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def setup_project(tmp: Path, *, name: str, required_only_check: str | None = None):
    sdir = tmp / f"state-{name}"
    fdir = tmp / f"factory-{name}"
    repo = make_repo(tmp, name=f"repo-{name}")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "extra.txt").write_text("init\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "chore: seed")

    os.environ["RUNWELD_STATE_DIR"] = str(sdir)
    run_cli(["factory", "init", "f", str(fdir)], cwd=repo, state_dir=sdir, check=True)
    run_cli(
        ["profile", "add", "fixture", "--factory", "f",
         "--primary", "gpt-5.4", "--primary-provider", "codex",
         "--secondary", "gpt-5.4-mini", "--secondary-provider", "codex"],
        cwd=repo, state_dir=sdir, check=True,
    )
    onboard_args = ["project", "onboard", "--factory", "f", "--profile", "fixture", "--slug", "app", "--phase-check", "true", "--full-check", "true"]
    if required_only_check:
        onboard_args.extend(["--required-check", required_only_check])
    run_cli(onboard_args, cwd=repo, state_dir=sdir, check=True)
    return sdir, fdir, repo


def prepare_compiled_plan(repo: Path, sdir: Path, task_id: str, *, gate: str | None = None, done_line: str, verification: dict | None = None):
    started = json.loads(
        run_cli(["task", "start", task_id, "--goal", f"Goal for {task_id}", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    tree = Path(started["worktree"])
    tdir = Path(started["task_dir"])
    complete_clarify(result="Update the sample app value.", cwd=tree, state_dir=sdir)
    run_cli(["prototype", "skip", "--by", "Oleg", "--words", "none", "--reason", "none"], cwd=tree, state_dir=sdir, check=True)
    run_cli(["plan", "start"], cwd=tree, state_dir=sdir, check=True)
    gate_hdr = f"Gate: {gate}\n\n" if gate else ""
    (tdir / "plan.md").write_text(
        f"# {task_id}\n\n{gate_hdr}## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\nUpdate app.\n\n## Done\n\n{done_line}\n",
        encoding="utf-8",
    )
    (tdir / "summary.md").write_text("Single phase plan.\n", encoding="utf-8")
    write_run_contract(tdir, phase_checks={1: ["test -f src/app.py"]}, verification=verification)
    run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
    satisfy_baseline(cwd=tree, state_dir=sdir)
    pref = db.get_project_by_key("f", "app")
    tref, _ = db.get_task(pref.id, task_id)
    return tref, tree, tdir


class TestRunweldEngineIntegrity(unittest.TestCase):
    def test_engine_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()

            # ------------------------------------------------------------------
            # 1. Feedback #1: Approve plan & run (start_background) MUST execute
            #    a real attempt instead of self-blocking with already_running!
            # ------------------------------------------------------------------
            sdir1, _fdir1, repo1 = setup_project(tmp, name="bg")
            tref1, tree1, _tdir1 = prepare_compiled_plan(repo1, sdir1, "bg-run", gate="small", done_line="1. Works — you check")

            # Recover two surviving shell checks without rerunning either [build#live-process-recovery].
            (sdir1 / "local").mkdir(exist_ok=True)
            (sdir1 / "local" / "resources.toml").write_text("[slots]\nchecks = 2\n")
            check_log, gate = tmp / "checks-ran", tmp / "checks-can-finish"
            run_cli(["task", "start", "check-recovery", "--goal", "Recover checks"], cwd=repo1, state_dir=sdir1, check=True)
            project = db.get_project_by_key("f", "app")
            check_ref, _ = db.get_task(project.id, "check-recovery")
            check_tree = check_ref.worktree
            commands = [f"echo {letter} >> '{check_log}'; while test ! -e '{gate}'; do sleep 0.05; done" for letter in ("a", "b")]
            with db.mutate_task_state(check_ref.pk) as state:
                state["stage"] = "review"
                state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
                state["run"]["checks"]["required"] = commands
            checker = [sys.executable, "-B", "-c", """
import asyncio, os, sys
from pathlib import Path
from runweld.engine.runner import TaskOrchestrator
from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref

async def checks():
    task = resolve_task_ref()
    orch = TaskOrchestrator()
    assert db.acquire_task_lease(task.pk, owner_pid=os.getpid(), worktree_path=str(Path.cwd()))[0]
    try:
        await asyncio.gather(*(orch._run_shell_check(
            task, load_state(task), cycle_id=1, cmd_str=cmd, cur_head=sys.argv[1], cancel_event=asyncio.Event(),
        ) for cmd in sys.argv[2:]))
    finally:
        db.release_task_lease(task.pk, owner_pid=os.getpid())

asyncio.run(checks())
""", git(check_tree, "rev-parse", "HEAD"), *commands]
            first_checker = subprocess.Popen(checker, cwd=check_tree)
            try:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if check_log.is_file() and len(check_log.read_text().splitlines()) == 2:
                        break
                    time.sleep(0.05)
                assert len(check_log.read_text().splitlines()) == 2
            except BaseException:
                gate.touch()
                raise
            finally:
                first_checker.kill()
                first_checker.wait(timeout=5)
            second_checker = subprocess.Popen(checker, cwd=check_tree)
            try:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    lease = db.get_task_lease(check_ref.pk)
                    if lease and lease["owner_pid"] == second_checker.pid:
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError("restarted driver did not adopt the shell checks")
            finally:
                gate.touch()
                assert second_checker.wait(timeout=15) == 0
            assert sorted(check_log.read_text().splitlines()) == ["a", "b"], "recovery repeated a surviving check"
            recovered_checks = db.list_attempts(check_ref.pk)
            assert len({a["subkey"] for a in recovered_checks}) == 2 and all(a["applied_at"] for a in recovered_checks)
            assert len(load_state(check_ref)["review"]["cycles"][0]["checks"]) == 2

            fake_bg_codex = write_fake_codex(
                tmp / "fake-codex-bg",
                """
import json, os, subprocess, sys
from pathlib import Path
prompt = sys.stdin.read()
cwd = Path(os.getcwd())
out_file = None
for i, a in enumerate(sys.argv):
    if a == "-o" and i + 1 < len(sys.argv):
        out_file = Path(sys.argv[i + 1])

if "Implementer Brief" in prompt:
    (cwd / "src" / "app.py").write_text("VALUE = 2\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=cwd, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "feat: update app"], cwd=cwd, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
    payload = {"status": "done", "became": "Updated VALUE to 2", "commits": [sha], "checks": {"test -f src/app.py": "passed"}}
elif "Reviewer Brief" in prompt:
    import re as _re
    cov = [{"req": r, "status": "verified", "evidence": "Checked in fixture"} for r in _re.findall(r"^- `((?:done|spec):[^`]+)`", prompt, _re.M)]
    payload = {"findings": [], "summary": "Clean", "coverage": cov}
elif "Judge Brief" in prompt:
    payload = {
        "verdict": "pass",
        "report": "Looks good",
        "predicted": "pass",
        "retro": "no",
        "decisions": [],
        "changes": [{"behavior": "Updated VALUE to 2", "plan_ref": "Phase 1"}],
    }
elif "Land Brief" in prompt:
    payload = {"guide": "## Review Guide\\n\\nCheck VALUE = 2.\\n"}
else:
    payload = {"status": "done"}

msg = json.dumps(payload)
if out_file:
    out_file.write_text(msg, encoding="utf-8")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "id": "m1", "text": msg}}))
""",
            )

            orch1 = TaskOrchestrator(binary_overrides={"codex": str(fake_bg_codex)})
            snap, _ = build_global_snapshot()
            t_snap = next(t for p in snap["projects"] for t in p["tasks"] if t["id"] == "bg-run")
            rev = t_snap["plan"]["review_revision"]
            assert rev

            # Approve plan with revision & auto-drive implementer -> reviewer -> judge -> lander -> human-gate
            res = asyncio.run(
                orch1.approve_stage(
                    tref1,
                    by="Oleg",
                    words="go",
                    revision=rev,
                    auto_run=True,
                    do_handoff=False,
                )
            )
            assert res["ok"] is True and res["approved_stage"] == "plan", res
            assert res["stage"] == "human-gate", res

            st_hg = load_state(tref1)
            attempts = db.list_attempts(tref1.pk)
            assert len(attempts) >= 4, f"expected implementer/reviewer/judge/lander attempts, got {attempts}"
            assert st_hg["stage"] == "human-gate", f"expected human-gate, got {st_hg['stage']} (attempts={attempts})"
            assert st_hg["human_gate"].get("page") is not None
            assert (tref1.task_dir / "guide.md").is_file()

            # ------------------------------------------------------------------
            # 2. Feedback #2: Human Gate acceptance MUST bind to page_revision
            #    (even when HEAD is unchanged and only guide/message changed!)
            # ------------------------------------------------------------------
            snap_hg, _ = build_global_snapshot()
            t_hg = next(t for p in snap_hg["projects"] for t in p["tasks"] if t["id"] == "bg-run")
            page_rev_a = t_hg["human_gate"]["page"]["revision"]
            assert page_rev_a

            # Rewrite acceptance page on the SAME HEAD -> new page revision
            run_cli(["human-gate", "page", "write", "--guide", "## Updated Review Guide\n\nNew instructions.\n"], cwd=tree1, state_dir=sdir1, check=True)
            snap_hg2, _ = build_global_snapshot()
            t_hg2 = next(t for p in snap_hg2["projects"] for t in p["tasks"] if t["id"] == "bg-run")
            page_rev_b = t_hg2["human_gate"]["page"]["revision"]
            assert page_rev_b != page_rev_a

            # Old page_revision A must fail!
            try:
                asyncio.run(orch1.approve_stage(tref1, by="Oleg", words="ok", revision=page_rev_a, auto_run=False, do_handoff=False))
                raise AssertionError("expected stale page_revision refusal")
            except RunweldError as exc:
                assert "page-stale" in exc.message

            # Direct on-disk edit to guide.md (without `human-gate page write`) MUST change
            # snapshot page.revision, set guide_drifted=True, and refuse acceptance via Orchestrator & CLI!
            guide_file = tref1.task_dir / "guide.md"
            original_guide_disk = guide_file.read_text(encoding="utf-8")
            guide_file.write_text("## Tampered On Disk\n\nSilent change.\n", encoding="utf-8")
            snap_tampered, _ = build_global_snapshot()
            t_tampered = next(t for p in snap_tampered["projects"] for t in p["tasks"] if t["id"] == "bg-run")
            assert "Tampered On Disk" in (t_tampered["artifacts"]["guide_md"] or "")
            page_rev_tampered = t_tampered["human_gate"]["page"]["revision"]
            assert page_rev_tampered != page_rev_b, "direct guide.md edit must change live page.revision"
            assert t_tampered["human_gate"]["page"]["guide_drifted"] is True
            for bad_rev in (page_rev_b, page_rev_tampered):
                try:
                    asyncio.run(orch1.approve_stage(tref1, by="Oleg", words="ok", revision=bad_rev, auto_run=False, do_handoff=False))
                    raise AssertionError(f"expected page-stale refusal for tampered guide.md (rev={bad_rev})")
                except RunweldError as exc:
                    assert "page-stale" in exc.message
                cli_app_tampered = run_cli(
                    ["approve", "bg-run", "--revision", bad_rev, "--by", "Oleg", "--words", "ok", "--no-auto"],
                    cwd=tree1, state_dir=sdir1,
                )
                assert cli_app_tampered.returncode != 0 and "page-stale" in cli_app_tampered.stderr
            cli_tampered = run_cli(["human-gate", "accept", "--by", "Oleg", "--words", "ok"], cwd=tree1, state_dir=sdir1)
            assert cli_tampered.returncode != 0 and "page-stale" in cli_tampered.stderr

            # Restore / re-publish explicitly -> guide_drifted clears and acceptance succeeds via `runweld approve --revision`!
            guide_file.write_text(original_guide_disk, encoding="utf-8")
            snap_restored, _ = build_global_snapshot()
            t_restored = next(t for p in snap_restored["projects"] for t in p["tasks"] if t["id"] == "bg-run")
            assert t_restored["human_gate"]["page"]["guide_drifted"] is False
            assert t_restored["human_gate"]["page"]["revision"] == page_rev_b

            acc_res = json.loads(
                run_cli(
                    ["approve", "bg-run", "--revision", page_rev_b, "--by", "Oleg", "--words", "ok", "--no-auto", "--json"],
                    cwd=tree1, state_dir=sdir1, check=True,
                ).stdout
            )
            assert acc_res["stage"] == "finish"

            # Post-acceptance commit on ff-only task: `finish apply` -> acceptance-stale,
            # AND `finish link` / `finish confirm` MUST ALSO refuse (`wrong-finish-mode`)
            # without mutating `main` or marking the task `merged`!
            main_before = git(repo1, "rev-parse", "main")
            (tree1 / "src" / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            git(tree1, "add", "src/app.py")
            git(tree1, "commit", "-m", "chore: unreviewed post-acceptance commit")
            r_apply = run_cli(["finish", "apply"], cwd=tree1, state_dir=sdir1)
            assert r_apply.returncode != 0 and "acceptance-stale" in r_apply.stderr
            r_link = run_cli(["finish", "link", "https://example.test/pr/fake"], cwd=tree1, state_dir=sdir1)
            assert r_link.returncode != 0 and "wrong-finish-mode" in r_link.stderr
            r_confirm = run_cli(["finish", "confirm"], cwd=tree1, state_dir=sdir1)
            assert r_confirm.returncode != 0 and "wrong-finish-mode" in r_confirm.stderr
            st_after_exploit = load_state(tref1)
            assert st_after_exploit["status"] == "active" and st_after_exploit["stage"] == "finish"
            assert not st_after_exploit["finish"].get("request_url")
            assert git(repo1, "rev-parse", "main") == main_before

            # ------------------------------------------------------------------
            # 3. Feedback #3: Recovery with live external worker/CLI MUST NOT mark
            #    the attempt stopped and MUST block a second Run in the worktree!
            # ------------------------------------------------------------------
            sdir3, _fdir3, repo3 = setup_project(tmp, name="live")
            tref3, tree3, _tdir3 = prepare_compiled_plan(repo3, sdir3, "live-task", gate="small", done_line="1. Works — you check")
            rev3 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree3, state_dir=sdir3, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev3, "--by", "Oleg", "--words", "go"], cwd=tree3, state_dir=sdir3, check=True)

            # Launch a real live subprocess in its own process group simulating an active CLI / orphaned worker
            live_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            try:
                live_pgid = os.getpgid(live_proc.pid)
                db.insert_attempt(
                    tref3.pk,
                    stage="build",
                    subkey="phase-1",
                    role="implementer",
                    provider="codex",
                    model="gpt-5.4-mini",
                    status="running",
                    owner_pid=999999,  # simulate dead old daemon
                    worker_pid=live_proc.pid,
                    worker_pgid=live_pgid,
                )

                # TaskOrchestrator().recover() MUST NOT stop a live worker attempt!
                orch_recover = TaskOrchestrator()
                assert orch_recover.recover() == 0
                atts_after = db.list_attempts(tref3.pk)
                assert atts_after[0]["status"] == "running", f"live worker attempt must stay running across recovery: {atts_after}"
                assert db.has_live_task_process(tref3.pk, worktree_path=str(tree3)) is not None

                snap_live, _ = build_global_snapshot()
                assert tref3.full_id in snap_live["running_tasks"]
                t_live = next(t for p in snap_live["projects"] for t in p["tasks"] if t["id"] == "live-task")
                assert t_live["state"] == "running" and t_live["is_running"] is True

                # Detached CLI `runweld run` MUST NOT spawn a second executor!
                cli_dup = run_cli(["run", "live-task", "--detach", "--json"], cwd=tree3, state_dir=sdir3, check=False)
                dup_resp = json.loads(cli_dup.stdout)
                assert dup_resp["ok"] is False and dup_resp["outcome"] == "already_running", dup_resp
                assert len(db.list_attempts(tref3.pk)) == 1

                # Direct drive_task() from CLI MUST ALSO refuse!
                direct_res = asyncio.run(orch_recover.drive_task(tref3))
                assert direct_res["outcome"] == "already_running"
                assert len(db.list_attempts(tref3.pk)) == 1
            finally:
                try:
                    # Keep the daemon from recovering the attempt before the assertion below.
                    run_cli(["daemon", "stop"], cwd=tree3, state_dir=sdir3, check=True)
                finally:
                    live_proc.terminate()
                    live_proc.wait(timeout=5)

            # Once process is dead, recover() cleanly marks it stopped
            orch_clean = TaskOrchestrator()
            stopped_n = orch_clean.recover()
            assert stopped_n == 1
            assert db.list_attempts(tref3.pk)[0]["status"] == "stopped"

            # ------------------------------------------------------------------
            # 4. Second feedback #1: judge land revert refuses dirty tree!
            # ------------------------------------------------------------------
            sdir4, _fdir4, repo4 = setup_project(tmp, name="revert")
            tref4, tree4, _tdir4 = prepare_compiled_plan(repo4, sdir4, "rev-task", gate="small", done_line="1. Works — you check")
            rev4 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree4, state_dir=sdir4, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev4, "--by", "Oleg", "--words", "go"], cwd=tree4, state_dir=sdir4, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree4, state_dir=sdir4, check=True)
            (tree4 / "src" / "app.py").write_text("VALUE = 4\n", encoding="utf-8")
            git(tree4, "add", "src/app.py")
            git(tree4, "commit", "-m", "feat: four")
            sha4 = git(tree4, "rev-parse", "HEAD")
            run_cli(["build", "phase", "report", "1", "--became", "four", "--commit", sha4, "--check", "test -f src/app.py", "passed"], cwd=tree4, state_dir=sdir4, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree4, state_dir=sdir4, check=True)
            run_cli(["review", "start"], cwd=tree4, state_dir=sdir4, check=True)
            run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree4, state_dir=sdir4, check=True)
            run_cli(["review", "complete", "--assignment", "cycle-1-initial", "--range", f"{load_state(tref4)['base']}..{sha4}"], cwd=tree4, state_dir=sdir4, check=True)
            run_cli(
                [
                    "judge", "verdict", "pass", "--report", "ok", "--engine", "codex", "--predicted", "pass", "--retro", "no",
                    "--changes-json", json.dumps([{"behavior": "Set VALUE to 4", "plan_ref": "Phase 1"}]),
                ],
                cwd=tree4, state_dir=sdir4, check=True,
            )
            run_cli(["judge", "land", "backup"], cwd=tree4, state_dir=sdir4, check=True)

            # Dirty uncommitted edit MUST NOT be destroyed by judge land revert
            (tree4 / "src" / "app.py").write_text("VALUE = UNCOMMITTED\n", encoding="utf-8")
            p_rev = run_cli(["judge", "land", "revert"], cwd=tree4, state_dir=sdir4, check=False)
            assert p_rev.returncode != 0 and "dirty-tree" in p_rev.stderr
            assert (tree4 / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = UNCOMMITTED\n"

            # Explicit --force discards and reverts cleanly
            run_cli(["judge", "land", "revert", "--force"], cwd=tree4, state_dir=sdir4, check=True)
            assert (tree4 / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 4\n"

            # ------------------------------------------------------------------
            # 5. Second feedback #2: required-only check (absent from full) MUST
            #    be treated as missing AND block judge verdict pass on failure!
            # ------------------------------------------------------------------
            sdir5, _fdir5, repo5 = setup_project(tmp, name="reqchk", required_only_check="test -f MUST_EXIST")
            tref5, tree5, _tdir5 = prepare_compiled_plan(repo5, sdir5, "req-task", gate="small", done_line="1. Works — you check")
            rev5 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree5, state_dir=sdir5, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev5, "--by", "Oleg", "--words", "go"], cwd=tree5, state_dir=sdir5, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree5, state_dir=sdir5, check=True)
            (tree5 / "src" / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
            git(tree5, "add", "src/app.py")
            git(tree5, "commit", "-m", "feat: five")
            sha5 = git(tree5, "rev-parse", "HEAD")
            run_cli(["build", "phase", "report", "1", "--became", "five", "--commit", sha5, "--check", "test -f src/app.py", "passed"], cwd=tree5, state_dir=sdir5, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree5, state_dir=sdir5, check=True)
            run_cli(["review", "start"], cwd=tree5, state_dir=sdir5, check=True)
            run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree5, state_dir=sdir5, check=True)
            st5 = load_state(tref5)
            ok5, missing5, _failed5 = checks_satisfied(st5, st5["review"]["cycles"][-1], sha5)
            assert not ok5 and "test -f MUST_EXIST" in missing5, f"required-only check was ignored: {missing5}"

            run_cli(["review", "checks", "record", "--cmd", "test -f MUST_EXIST", "--exit", "1"], cwd=tree5, state_dir=sdir5, check=True)
            run_cli(["review", "complete", "--assignment", "cycle-1-initial", "--range", f"{st5['base']}..{sha5}"], cwd=tree5, state_dir=sdir5, check=True)
            st5b = load_state(tref5)
            ok5b, missing5b, failed5b = checks_satisfied(st5b, st5b["review"]["cycles"][-1], sha5)
            assert ok5b and not missing5b and "test -f MUST_EXIST" in failed5b
            p_pass = run_cli(["judge", "verdict", "pass", "--report", "try pass", "--engine", "codex", "--predicted", "pass"], cwd=tree5, state_dir=sdir5, check=False)
            assert p_pass.returncode != 0 and "mandatory-check-failed" in p_pass.stderr

            # ------------------------------------------------------------------
            # 6. Uniform Task verification: automated Done cases ALWAYS require
            #    E2E verifier (no gate_level tiers, legacy Gate: ignored cleanly)!
            # ------------------------------------------------------------------
            sdir6, _fdir6, repo6 = setup_project(tmp, name="promo")
            tref6, tree6, _tdir6 = prepare_compiled_plan(
                repo6, sdir6, "promo-task", gate="small", done_line="1. CLI prints VALUE=6",
                verification={1: {
                    "setup": "Use the reviewed src/app.py in the task worktree",
                    "action": "Run Python and import VALUE from src.app",
                    "interactions": ["Print VALUE to stdout"],
                    "expected": "stdout contains 6",
                    "cleanup": "Remove Python's generated import cache",
                    "needs": [], "mocks": [],
                }},
            )
            st6_compiled = load_state(tref6)
            assert "gate_level" not in st6_compiled["plan"], st6_compiled["plan"]
            assert st6_compiled["plan"]["done_cases"][0]["manual"] is False, "Legacy Gate: small must be ignored; non-manual Done cases stay automated"
            rev6 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree6, state_dir=sdir6, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev6, "--by", "Oleg", "--words", "go"], cwd=tree6, state_dir=sdir6, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree6, state_dir=sdir6, check=True)
            (tree6 / "src" / "app.py").write_text("VALUE = 6\n", encoding="utf-8")
            git(tree6, "add", "src/app.py")
            git(tree6, "commit", "-m", "feat: six")
            sha6_p = git(tree6, "rev-parse", "HEAD")
            run_cli(["build", "phase", "report", "1", "--became", "six", "--commit", sha6_p, "--check", "test -f src/app.py", "passed"], cwd=tree6, state_dir=sdir6, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree6, state_dir=sdir6, check=True)
            sha6 = git(tree6, "rev-parse", "HEAD")
            cyc6 = json.loads(run_cli(["review", "start", "--json"], cwd=tree6, state_dir=sdir6, check=True).stdout)
            assert "gate_level" not in cyc6 and "promoted_paths" not in cyc6, cyc6
            run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree6, state_dir=sdir6, check=True)
            run_cli(["review", "complete", "--assignment", "cycle-1-initial", "--range", f"{load_state(tref6)['base']}..{sha6}"], cwd=tree6, state_dir=sdir6, check=True)
            # Judge brief MUST require missing verify result for automated Done case 1!
            p_jb = run_cli(["judge", "brief"], cwd=tree6, state_dir=sdir6, check=False)
            assert p_jb.returncode != 0 and "verify-missing" in p_jb.stderr

            # ------------------------------------------------------------------
            # 7. Second feedback #5: Autonomous Judge re-evaluates after human
            #    answers `question` (and does not infinite-loop on `evidence-owed`)
            # ------------------------------------------------------------------
            sdir7, _fdir7, repo7 = setup_project(tmp, name="judge-q")
            tref7, tree7, _tdir7 = prepare_compiled_plan(repo7, sdir7, "jq-task", gate="small", done_line="1. Works — you check")
            rev7 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree7, state_dir=sdir7, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev7, "--by", "Oleg", "--words", "go"], cwd=tree7, state_dir=sdir7, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree7, state_dir=sdir7, check=True)
            (tree7 / "src" / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
            git(tree7, "add", "src/app.py")
            git(tree7, "commit", "-m", "feat: seven")
            sha7 = git(tree7, "rev-parse", "HEAD")
            run_cli(["build", "phase", "report", "1", "--became", "seven", "--commit", sha7, "--check", "test -f src/app.py", "passed"], cwd=tree7, state_dir=sdir7, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree7, state_dir=sdir7, check=True)

            judge_calls_file = tmp / "judge-calls.json"
            judge_calls_file.write_text("0", encoding="utf-8")
            fake_jq_codex = write_fake_codex(
                tmp / "fake-codex-jq",
                f"""
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
out_file = None
for i, a in enumerate(sys.argv):
    if a == "-o" and i + 1 < len(sys.argv):
        out_file = Path(sys.argv[i + 1])
calls_file = Path({str(judge_calls_file)!r})

if "Reviewer Brief" in prompt:
    import re as _re
    cov = [{{"req": r, "status": "verified", "evidence": "Checked in fixture"}} for r in _re.findall(r"^- `((?:done|spec):[^`]+)`", prompt, _re.M)]
    payload = {{"findings": [], "summary": "Clean", "coverage": cov}}
elif "Judge Brief" in prompt:
    n = int(calls_file.read_text(encoding="utf-8")) + 1
    calls_file.write_text(str(n), encoding="utf-8")
    if n == 1:
        payload = {{"verdict": "evidence-owed", "owed": "reviewer", "report": "Re-verify reviewer once"}}
    elif "Human answer to question:" not in prompt:
        payload = {{"verdict": "question", "report": "Need confirmation", "question": "Keep VALUE=7?", "predicted": "pass", "decisions": []}}
    else:
        payload = {{"verdict": "pass", "report": "Confirmed with human answer", "retro": "no", "decisions": [], "changes": [{{"behavior": "Kept VALUE=7", "plan_ref": "Phase 1"}}]}}
elif "Land Brief" in prompt:
    payload = {{"guide": "## Review Guide\\n\\nConfirmed VALUE=7.\\n"}}
else:
    payload = {{"status": "done"}}

msg = json.dumps(payload)
if out_file:
    out_file.write_text(msg, encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "id": "m1", "text": msg}}}}))
""",
            )
            orch7 = TaskOrchestrator(binary_overrides={"codex": str(fake_jq_codex)})
            r1 = asyncio.run(orch7.drive_task(tref7))
            assert r1["outcome"] == "waiting_human"
            st7_q = load_state(tref7)
            assert st7_q["judge"]["pending_question"]["text"] == "Keep VALUE=7?"
            assert int(judge_calls_file.read_text(encoding="utf-8")) == 2, "expected evidence-owed -> re-review -> judge question"

            # Human answers the question -> drive_task MUST re-invoke judge and reach human-gate!
            run_cli(["judge", "answer", "--text", "Yes, keep VALUE=7"], cwd=tree7, state_dir=sdir7, check=True)
            r2 = asyncio.run(orch7.drive_task(tref7))
            assert r2["ok"] is True and r2["stage"] == "human-gate", f"expected human-gate after judge answer, got {r2}"
            assert int(judge_calls_file.read_text(encoding="utf-8")) == 3

            # ------------------------------------------------------------------
            # 8. Live docs/CLI integrity checks: FORMAT.md, reviewer.md, task path,
            #    task config check --json & task executors --json
            # ------------------------------------------------------------------
            fmt_text = (REPO_ROOT / "resources" / "workflow" / "spec" / "references" / "FORMAT.md").read_text(encoding="utf-8")
            blocks = re.findall(r"```markdown\n(.*?)\n```", fmt_text, flags=re.DOTALL)
            draft_block = next(b for b in blocks if "## Why" in b and "## Spec" in b)
            parsed_fmt = parse_spec_draft(draft_block)
            assert not parsed_fmt["problems"], f"FORMAT.md example must pass parse_spec_draft: {parsed_fmt['problems']}"
            assert len(parsed_fmt["entries"]) == 3

            reviewer_md = (REPO_ROOT / "resources" / "agents" / "reviewer.md").read_text(encoding="utf-8")
            for kind in FINDING_KINDS:
                assert f"`{kind}`" in reviewer_md, f"resources/agents/reviewer.md missing finding kind `{kind}`"
            assert "`question`" not in reviewer_md and "`suggestion`" not in reviewer_md

            # `runweld task path <area>` inside worktree resolves <task_dir>/artifacts/<area>
            tp = run_cli(["task", "path", "browser-test"], cwd=tree7, state_dir=sdir7, check=True).stdout.strip()
            assert tp == str(tref7.task_dir / "artifacts" / "browser-test"), f"unexpected task path: {tp}"

            # `runweld task config check --json` & `runweld task executors --json` inside worktree auto-detect task!
            chk_json = json.loads(run_cli(["task", "config", "check", "--json"], cwd=tree7, state_dir=sdir7, check=True).stdout)
            assert chk_json["ok"] is True and f"task:{tref7.task_id}" in chk_json["source"], chk_json
            ex_json = json.loads(run_cli(["task", "executors", "--json"], cwd=tree7, state_dir=sdir7, check=True).stdout)
            assert f"task:{tref7.task_id}" in ex_json["source"] and ex_json["tiers"]["secondary"]["provider"] == "codex", ex_json

            # `resources/workflow/run-file/references/example.run.toml` parses cleanly with current schema
            ex_toml = tomllib.loads((REPO_ROOT / "resources" / "workflow" / "run-file" / "references" / "example.run.toml").read_text(encoding="utf-8"))
            norm_ex = _normalize_run_dict(ex_toml)
            assert norm_ex["tiers"]["secondary"]["provider"]
            assert norm_ex["tiers"]["secondary"]["model"]
            assert norm_ex["checks"]["required"]
            assert norm_ex["runtime"]["workspace"] in ("worktree", "branch")

            # Every `runweld help guide <topic>` referenced in resources/{workflow,agents,references}/ resolves
            found_topics = set()
            for base_dir in (REPO_ROOT / "resources" / "workflow", REPO_ROOT / "resources" / "agents", REPO_ROOT / "resources" / "references"):
                for md in base_dir.rglob("*.md"):
                    text = md.read_text(encoding="utf-8")
                    for m in re.finditer(r"runweld help guide ([a-z][a-z0-9-]+)", text):
                        found_topics.add(m.group(1))
            assert found_topics, "expected at least one `runweld help guide <topic>` reference"
            for topic in sorted(found_topics):
                body = load_topic_guide(topic)
                assert body.strip(), f"empty topic guide for {topic}"

            # ------------------------------------------------------------------
            # 9. `merge-request` finish integrity: `finish link` & `finish confirm`
            #    must independently refuse post-acceptance commits and guide.md drift!
            # ------------------------------------------------------------------
            sdir9, _fdir9, repo9 = setup_project(tmp, name="mr-integrity")
            t9_out = json.loads(
                run_cli(
                    ["task", "start", "mr-guard", "--goal", "Verify merge-request guards", "--finish-how", "merge-request", "--json"],
                    cwd=repo9,
                    state_dir=sdir9,
                    check=True,
                ).stdout
            )
            tree9, tdir9 = Path(t9_out["worktree"]), Path(t9_out["task_dir"])
            pref9 = db.get_project_by_key("f", "app")
            assert pref9 is not None
            tref9, _ = db.get_task(pref9.id, "mr-guard")
            assert tref9 is not None
            complete_clarify(result="Change the sample app and verify merge-request integration.", cwd=tree9, state_dir=sdir9)
            run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["plan", "start"], cwd=tree9, state_dir=sdir9, check=True)
            (tdir9 / "plan.md").write_text(
                "# Plan: MR Guard\n\n## Phases\n\n### Phase 1: Update\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Check — you check\n",
                encoding="utf-8",
            )
            write_run_contract(tdir9, phase_checks={1: ["test -f src/app.py"]})
            run_cli(["plan", "compile"], cwd=tree9, state_dir=sdir9, check=True)
            (tdir9 / "summary.md").write_text("Update src/app.py.\n", encoding="utf-8")
            satisfy_baseline(cwd=tree9, state_dir=sdir9)
            rev9 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree9, state_dir=sdir9, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev9, "--by", "Oleg", "--words", "go"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree9, state_dir=sdir9, check=True)
            (tree9 / "src" / "app.py").write_text("VALUE = 9\n", encoding="utf-8")
            git(tree9, "add", "src/app.py")
            git(tree9, "commit", "-m", "feat: nine")
            sha9 = git(tree9, "rev-parse", "HEAD")
            run_cli(["build", "phase", "report", "1", "--became", "nine", "--commit", sha9, "--check", "test -f src/app.py", "passed"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["build", "phase", "done", "1"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["review", "start"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0", "--head", sha9], cwd=tree9, state_dir=sdir9, check=True)
            rb9 = json.loads(run_cli(["review", "brief", "--json"], cwd=tree9, state_dir=sdir9, check=True).stdout)
            run_cli(["review", "complete", "--assignment", rb9["assignment"], "--range", rb9["range"]], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["judge", "brief"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(
                [
                    "judge", "verdict", "pass", "--report", "ok", "--predicted", "pass", "--engine", "codex", "--retro", "no",
                    "--changes-json", json.dumps([{"behavior": "Set VALUE to 9", "plan_ref": "Phase 1"}]),
                ],
                cwd=tree9, state_dir=sdir9, check=True,
            )
            run_cli(["judge", "land", "backup"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["judge", "land", "record", "--head", sha9], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["judge", "land", "verify"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["human-gate", "page", "write", "--guide", "Check VALUE=9.", "--message", "feat: set VALUE=9"], cwd=tree9, state_dir=sdir9, check=True)
            run_cli(["human-gate", "accept", "--by", "Oleg", "--words", "accepted"], cwd=tree9, state_dir=sdir9, check=True)

            # Tampering guide.md after acceptance blocks `finish link`
            g9_path = tdir9 / "guide.md"
            g9_orig = g9_path.read_text(encoding="utf-8")
            g9_path.write_text("Tampered after acceptance.\n", encoding="utf-8")
            r_mr_tamper = run_cli(["finish", "link", "https://example.test/pr/9"], cwd=tree9, state_dir=sdir9)
            assert r_mr_tamper.returncode != 0 and "page-stale" in r_mr_tamper.stderr
            g9_path.write_text(g9_orig, encoding="utf-8")

            # Adding an unreviewed commit after acceptance blocks `finish link`
            (tree9 / "src" / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
            git(tree9, "add", "src/app.py")
            git(tree9, "commit", "-m", "chore: extra commit before link")
            r_mr_link_stale = run_cli(["finish", "link", "https://example.test/pr/9"], cwd=tree9, state_dir=sdir9)
            assert r_mr_link_stale.returncode != 0 and "acceptance-stale" in r_mr_link_stale.stderr

            # Reset back to accepted HEAD -> `finish link` succeeds
            git(tree9, "reset", "--hard", sha9)
            run_cli(["finish", "link", "https://example.test/pr/9"], cwd=tree9, state_dir=sdir9, check=True)

            # Adding an unreviewed commit AFTER `finish link` blocks `finish confirm`
            (tree9 / "src" / "app.py").write_text("VALUE = 100\n", encoding="utf-8")
            git(tree9, "add", "src/app.py")
            git(tree9, "commit", "-m", "chore: extra commit before confirm")
            r_mr_confirm_stale = run_cli(["finish", "confirm"], cwd=tree9, state_dir=sdir9)
            assert r_mr_confirm_stale.returncode != 0 and "acceptance-stale" in r_mr_confirm_stale.stderr
            assert load_state(tref9)["status"] == "active"

            # Reset back to accepted HEAD -> `finish confirm` succeeds cleanly!
            git(tree9, "reset", "--hard", sha9)
            fin9 = json.loads(
                run_cli(
                    ["finish", "confirm", "--json"],
                    cwd=tree9,
                    state_dir=sdir9,
                    env={"RUNWELD_HC_BIN": "/nonexistent-hc"},
                    check=True,
                ).stdout
            )
            assert fin9["status"] == "merged"
            run_cli(["daemon", "stop"], cwd=repo9, state_dir=sdir9, check=False)

            # ------------------------------------------------------------------
            # 10. `runweld update` refreshes already-installed managed skills and
            #     auto-restarts running UI + execution daemons (respecting `--no-restart`)
            # ------------------------------------------------------------------
            upd_home = tmp / "upd-home"
            upd_home.mkdir()
            # Managed targets: agents + agy (both have SKILL.md AND .runweld-skill.json)
            for rel_skill in (".agents/skills/runweld", ".gemini/config/skills/runweld"):
                sdir_skill = upd_home / rel_skill
                sdir_skill.mkdir(parents=True, exist_ok=True)
                (sdir_skill / "SKILL.md").write_text("# old skill\n", encoding="utf-8")
                (sdir_skill / ".runweld-skill.json").write_text(json.dumps({"skill": "runweld", "version": "0.0.1"}), encoding="utf-8")
            # Unmanaged skill target: claude has SKILL.md but NO .runweld-skill.json marker -> MUST stay untouched
            unmanaged_claude = upd_home / ".claude" / "skills" / "runweld"
            unmanaged_claude.mkdir(parents=True, exist_ok=True)
            (unmanaged_claude / "SKILL.md").write_text("# custom user skill\n", encoding="utf-8")
            # Detected client directory without skill installed: codex -> MUST NOT be installed
            (upd_home / ".codex").mkdir(parents=True, exist_ok=True)

            calls = []

            def fake_subproc_run(cmd, check=False):
                calls.append(list(cmd))
                return SimpleNamespace(returncode=0)

            stopped = []
            env_upd = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
            env_upd["HOME"] = str(upd_home)
            with (
                patch.dict(os.environ, env_upd, clear=True),
                patch("runweld.ui.daemon.daemon_status", return_value={"running": True, "port": 7456}),
                patch("runweld.ui.daemon.stop_daemon", side_effect=lambda: stopped.append("ui")),
                patch("runweld.engine.supervisor.daemon_status", return_value={"running": True, "pid": 99999}),
                patch("runweld.engine.supervisor.stop_daemon", side_effect=lambda: stopped.append("exec") or {"running": False, "pid": None}),
                patch("runweld.cli.commands.base.subprocess.run", side_effect=fake_subproc_run),
            ):
                rc = cmd_update(SimpleNamespace(prefix=str(tmp / "pfx"), no_restart=False))
                assert rc == 0
                assert stopped == ["ui", "exec"], stopped
                assert len(calls) == 4, calls
                assert calls[0][0] == "bash" and calls[0][1].endswith("install.sh")
                assert "--prefix" in calls[0]
                assert calls[1][1:] == ["skills", "install", "--target", "agents", "--target", "agy"], calls[1]
                assert calls[2][1:] == ["ui", "start", "--port", "7456"], calls[2]
                assert calls[3][1:] == ["daemon", "start"], calls[3]

                # `--no-restart` skips UI and execution daemon restarts but still refreshes managed skills
                calls.clear()
                stopped.clear()
                rc2 = cmd_update(SimpleNamespace(prefix=str(tmp / "pfx"), no_restart=True))
                assert rc2 == 0 and stopped == [], (rc2, stopped)
                assert len(calls) == 2, calls
                assert calls[0][0] == "bash" and calls[0][1].endswith("install.sh")
                assert calls[1][1:] == ["skills", "install", "--target", "agents", "--target", "agy"], calls[1]

            # When daemons are stopped and no managed skills exist, only `install.sh` runs
            empty_home = tmp / "upd-empty-home"
            empty_home.mkdir()
            env_empty = {**env_upd, "HOME": str(empty_home)}
            calls.clear()
            stopped.clear()
            with (
                patch.dict(os.environ, env_empty, clear=True),
                patch("runweld.ui.daemon.daemon_status", return_value={"running": False, "port": None}),
                patch("runweld.ui.daemon.stop_daemon", side_effect=lambda: stopped.append("ui")),
                patch("runweld.engine.supervisor.daemon_status", return_value={"running": False, "pid": None}),
                patch("runweld.engine.supervisor.stop_daemon", side_effect=lambda: stopped.append("exec")),
                patch("runweld.cli.commands.base.subprocess.run", side_effect=fake_subproc_run),
            ):
                rc3 = cmd_update(SimpleNamespace(prefix=str(tmp / "pfx"), no_restart=False))
                assert rc3 == 0 and stopped == [] and len(calls) == 1, (rc3, stopped, calls)

            # Non-zero exit from skills refresh aborts before daemon restarts
            calls.clear()
            stopped.clear()

            def fail_on_skills(cmd, check=False):
                calls.append(list(cmd))
                return SimpleNamespace(returncode=2 if len(cmd) > 1 and cmd[1] == "skills" else 0)

            with (
                patch.dict(os.environ, env_upd, clear=True),
                patch("runweld.ui.daemon.daemon_status", return_value={"running": True, "port": 7456}),
                patch("runweld.ui.daemon.stop_daemon", side_effect=lambda: stopped.append("ui")),
                patch("runweld.engine.supervisor.daemon_status", return_value={"running": True, "pid": 99999}),
                patch("runweld.engine.supervisor.stop_daemon", side_effect=lambda: stopped.append("exec")),
                patch("runweld.cli.commands.base.subprocess.run", side_effect=fail_on_skills),
            ):
                rc4 = cmd_update(SimpleNamespace(prefix=str(tmp / "pfx"), no_restart=False))
                assert rc4 == 2 and stopped == [] and len(calls) == 2, (rc4, stopped, calls)

            # If the old execution daemon refuses to stop, fail loudly instead of silently keeping it
            calls.clear()
            with (
                patch.dict(os.environ, env_empty, clear=True),
                patch("runweld.ui.daemon.daemon_status", return_value={"running": False, "port": None}),
                patch("runweld.engine.supervisor.daemon_status", return_value={"running": True, "pid": 99999}),
                patch("runweld.engine.supervisor.stop_daemon", return_value={"running": True, "pid": 99999}),
                patch("runweld.cli.commands.base.subprocess.run", side_effect=fake_subproc_run),
            ):
                try:
                    cmd_update(SimpleNamespace(prefix=str(tmp / "pfx"), no_restart=False))
                except RunweldError as exc:
                    assert exc.code == "daemon-stop-failed", exc
                else:
                    raise AssertionError("update did not fail when execution daemon stayed running")
                assert len(calls) == 1, calls

            # ------------------------------------------------------------------
            # 11. UI Independence: starting & shutting down the read-only UI server
            #     MUST NEVER interrupt a detached running task!
            # ------------------------------------------------------------------
            sdir11, _fdir11, repo11 = setup_project(tmp, name="ui-indep")
            tref11, tree11, _tdir11 = prepare_compiled_plan(repo11, sdir11, "indep-task", gate="small", done_line="1. Works — you check")
            rev11 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree11, state_dir=sdir11, check=True).stdout)["revision"]
            run_cli(["plan", "approve", "--revision", rev11, "--by", "Oleg", "--words", "go"], cwd=tree11, state_dir=sdir11, check=True)

            # A transition failure survives client loss and remains visible [build#run-failure].
            orch_failure = TaskOrchestrator()

            async def fail_transition(*_args):
                db.insert_attempt(tref11.pk, stage="build", role="implementer", subkey="fixture-result", provider="codex", status="done")
                raise RunweldError("transition-failed", "could not record completed result: fixture-secret-value")

            orch_failure._drive_build_step = fail_transition
            os.environ["RUNWELD_TEST_API_KEY"] = "fixture-secret-value"
            try:
                failed = asyncio.run(orch_failure.drive_task(tref11))
            finally:
                os.environ.pop("RUNWELD_TEST_API_KEY")
            assert not failed["ok"] and failed["state"] == "blocked", failed
            assert "could not record completed result" in Path(failed["log_path"]).read_text()
            for cmd in (["next", "indep-task"], ["task", "status", "indep-task"]):
                view = json.loads(run_cli([*cmd, "--json"], cwd=tree11, state_dir=sdir11, check=True).stdout)
                assert view["state"] == "blocked" and view["display_status"]["log_path"] == failed["log_path"], view
            snap_failed, _ = build_global_snapshot()
            failure_card = next(t for p in snap_failed["projects"] for t in p["tasks"] if t["id"] == "indep-task")
            assert failure_card["state"] == "blocked" and "could not record completed result" in failure_card["state_reason"]
            notes = json.loads(run_cli(["daemon", "status", "--json"], cwd=tree11, state_dir=sdir11, check=True).stdout)
            assert any("could not record completed result" in n["cause"] and n["next_action"] for n in notes["pending_notifications"]), notes
            assert "fixture-secret-value" not in json.dumps(notes), notes

            # A failed native delivery remains pending across daemon restart [build#run-failure].
            calls_path, deliver_flag = tmp / "notification-calls", tmp / "notifications-enabled"
            fake_notifier = write_fake_codex(tmp / "fake-herdr-notify", f"""
import json, sys
from pathlib import Path
assert sys.argv[1:3] == ['notification', 'show']
delivered = Path({str(deliver_flag)!r}).is_file()
with Path({str(calls_path)!r}).open('a') as calls:
    calls.write(json.dumps({{'delivered': delivered, 'args': sys.argv[3:]}}) + '\\n')
sys.exit(0 if delivered else 1)
""")
            notifier_env = {"RUNWELD_HERDR_BIN": str(fake_notifier)}

            def notification_calls():
                return [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.is_file() else []

            def wait_until(predicate):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if predicate():
                        return
                    time.sleep(0.075)
                raise AssertionError("notification delivery did not reach the expected state")

            run_cli(["daemon", "start"], cwd=tree11, state_dir=sdir11, check=True, env=notifier_env)
            try:
                wait_until(lambda: len(notification_calls()) >= 1)
                assert not any(call["delivered"] for call in notification_calls())
                still_pending = json.loads(run_cli(["daemon", "status", "--json"], cwd=tree11, state_dir=sdir11, check=True).stdout)
                assert len(still_pending["pending_notifications"]) == 1, still_pending
                run_cli(["daemon", "stop"], cwd=tree11, state_dir=sdir11, check=True)
                deliver_flag.touch()
                run_cli(["daemon", "start"], cwd=tree11, state_dir=sdir11, check=True, env=notifier_env)
                wait_until(lambda: not json.loads(run_cli(
                    ["daemon", "status", "--json"], cwd=tree11, state_dir=sdir11, check=True,
                ).stdout)["pending_notifications"])
                run_cli(["daemon", "stop"], cwd=tree11, state_dir=sdir11, check=True)
                queue_run_notice(tref11, "blocked", "Second notification", "runweld next indep-task")
                run_cli(["daemon", "start"], cwd=tree11, state_dir=sdir11, check=True, env=notifier_env)
                wait_until(lambda: not json.loads(run_cli(
                    ["daemon", "status", "--json"], cwd=tree11, state_dir=sdir11, check=True,
                ).stdout)["pending_notifications"])
                delivered = [call["args"][2] for call in notification_calls() if call["delivered"]]
                assert len(delivered) == 2 and sum("could not record completed result" in body for body in delivered) == 1, delivered
            finally:
                run_cli(["daemon", "stop"], cwd=tree11, state_dir=sdir11, check=True)

            fake_slow_codex = write_fake_codex(
                tmp / "fake-codex-slow",
                """
import json, sys, time
if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "slow-indep"}), flush=True)
time.sleep(30)
""",
            )

            det11 = json.loads(
                run_cli(
                    ["run", "indep-task", "--detach", "--runner-bin", f"codex={fake_slow_codex}", "--json"],
                    cwd=tree11,
                    state_dir=sdir11,
                    check=True,
                ).stdout
            )
            assert det11["ok"] is True and det11["detached"] is True and det11["backend"] == "hc", det11

            try:
                deadline11 = time.monotonic() + 5.0
                while time.monotonic() < deadline11:
                    if db.has_live_task_process(tref11.pk) is not None:
                        break
                    time.sleep(0.05)
                assert db.has_live_task_process(tref11.pk) is not None, "detached task must be live before starting UI server"

                srv = None
                try:
                    srv = create_ui_server(port=0)
                except Exception as exc:
                    if "Operation not permitted" not in str(exc):
                        raise

                if srv is not None:
                    port11 = srv.server_address[1]
                    srv_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
                    srv_thread.start()
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port11}/api/state", timeout=5) as resp11:
                            assert resp11.status == 200
                            state11 = json.loads(resp11.read().decode("utf-8"))
                        assert state11.get("read_only") is True
                        t11_snap = next(t for p in state11["projects"] for t in p["tasks"] if t["id"] == "indep-task")
                        assert t11_snap["state"] == "running", f"expected state=='running', got {t11_snap['state']}"
                        assert tref11.full_id in state11["running_tasks"]
                    finally:
                        srv.shutdown()
                        srv.server_close()
                        srv_thread.join(timeout=5)
                else:
                    state11, _ = build_global_snapshot()
                    t11_snap = next(t for p in state11["projects"] for t in p["tasks"] if t["id"] == "indep-task")
                    assert t11_snap["state"] == "running"

                # After shutting down & closing the UI server, the detached task MUST STILL be alive!
                time.sleep(0.2)
                assert db.has_live_task_process(tref11.pk) is not None, (
                    "closing the read-only UI server MUST NOT stop a running detached task"
                )

                # Cleanly stop the detached task via `runweld stop`
                stop11 = json.loads(
                    run_cli(["stop", "indep-task", "--json"], cwd=tree11, state_dir=sdir11, check=True).stdout
                )
                assert stop11["ok"] is True and stop11["stopped"] is True, stop11
                assert db.has_live_task_process(tref11.pk) is None
            finally:
                if db.has_live_task_process(tref11.pk) is not None:
                    run_cli(["stop", "indep-task"], cwd=tree11, state_dir=sdir11, check=False)
                run_cli(["daemon", "stop"], cwd=tree11, state_dir=sdir11, check=False)


if __name__ == "__main__":
    unittest.main()
