"""Tests for orchestration diagnostics, timestamps, active worker confirmation, and --detach output."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from runweld.engine.herdr import herdr_labels, herdr_terminal_name
from runweld.engine.status import write_run_status
from runweld.engine.supervisor import run_supervised
from runweld.engine.worker import _worker_dir, worker_name
from runweld.state import db
from runweld.state.store import resolve_task_ref
from cli_helpers import complete_clarify, init_state_env, make_repo, onboard_repo, run_cli

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT_STR = str(REPO_ROOT)


def make_fake_worker_hc_terminal(
    fake_hc_root: Path,
    task_ref,
    attempt: dict,
    *,
    address: str,
    proc: subprocess.Popen,
    nonce: str,
    core_id: str = "fixture",
    tamper_ready_nonce: str | None = None,
) -> Path:
    """Create a real private worker reservation + ready record + matching fake_hc terminal."""
    directory = _worker_dir(task_ref, attempt["id"])
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    name = worker_name(task_ref, attempt["id"])
    cwd = str(task_ref.worktree.resolve())
    argv = [sys.executable, "-I", "-B", str(Path(ROOT_STR) / "src" / "runweld" / "engine" / "worker.py"), str(directory)]
    tab = f"tab-{herdr_terminal_name(task_ref)}"
    reservation = {
        "nonce": nonce,
        "name": name,
        "cwd": cwd,
        "argv": argv,
        "hc_bin": os.environ["RUNWELD_HC_BIN"],
        "core_id": core_id,
        "tab": tab,
        "provider": attempt["provider"],
        "task_uid": task_ref.full_id,
        "attempt_id": attempt["id"],
    }
    res_path = directory / "reservation.json"
    res_path.write_text(json.dumps(reservation) + "\n", encoding="utf-8")
    res_path.chmod(0o600)

    token = db.process_start_token(proc.pid)
    assert token, "expected valid OS process start token for live worker"
    ready = {
        "nonce": tamper_ready_nonce if tamper_ready_nonce is not None else nonce,
        "address": address,
        "pid": proc.pid,
        "token": token,
    }
    ready_path = directory / "ready.json"
    ready_path.write_text(json.dumps(ready) + "\n", encoding="utf-8")
    ready_path.chmod(0o600)

    labels = dict(
        arg.split("=", 1)
        for arg in (
            *herdr_labels(task_ref, herdr_terminal_name(task_ref), machine="test-local"),
            f"runweld.worker={nonce}",
        )
        if "=" in arg
    )
    fake_hc_root.mkdir(parents=True, exist_ok=True)
    term_record = {
        "name": name,
        "address": address,
        "labels": labels,
        "state": "live",
        "cwd": cwd,
        "argv": argv,
        "pid": proc.pid,
    }
    (fake_hc_root / f"{address}.json").write_text(json.dumps(term_record), encoding="utf-8")
    return directory


class TestRunweldOrchestrationDiagnostics(unittest.TestCase):
    def test_timestamps_active_workers_diagnostics_and_detach(self) -> None:
        with ExitStack() as cleanup:
            tmp = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=sdir)

            def cli(*args, cwd=repo, env=None, check=True):
                return run_cli(list(args), cwd=cwd, env=env, state_dir=sdir, check=check)

            cleanup.callback(cli, "ui", "stop", check=False)
            cleanup.callback(cli, "daemon", "stop", check=False)

            # ------------------------------------------------------------------
            # 1. Timestamps (`created_at`, `updated_at`, `last_activity_at`) + preserved order
            # ------------------------------------------------------------------
            t_alpha = json.loads(cli("task", "start", "alpha", "--goal", "Search tasks by title", "--json").stdout)
            t_beta = json.loads(cli("task", "start", "beta", "--goal", "Export tasks to CSV", "--json").stdout)
            ref_alpha = resolve_task_ref(task_id="alpha", cwd=Path(t_alpha["worktree"]))
            ref_beta = resolve_task_ref(task_id="beta", cwd=Path(t_beta["worktree"]))

            # Record a newer attempt on `alpha` WITHOUT updating `tasks.updated_at`
            att_done = db.insert_attempt(
                ref_alpha.pk,
                stage="build",
                subkey="phase-1",
                role="implementer",
                provider="codex",
                model="gpt-5.4-mini",
                status="running",
                started_at="2099-01-01T10:00:00Z",
                log_path=str(ref_alpha.task_dir / "logs" / "phase-1.log"),
                assignment={"version": 11, "schema": "phase", "scope": "build", "subkey": "phase-1", "before_head": "abc"},
            )
            db.finish_attempt(
                att_done["id"],
                status="done",
                ended_at="2099-01-01T10:05:00Z",
                summary="Completed phase 1",
                result_json={"secret_internal_blob": "DO_NOT_LEAK_RESULT_JSON"},
                result_head="deadbeef1234",
            )
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE task_attempts SET applied_at = ? WHERE id = ?",
                    ("2099-01-01T10:06:00Z", att_done["id"]),
                )

            listed = json.loads(cli("task", "list", "--json").stdout)
            assert [r["id"] for r in listed] == ["alpha", "beta"], f"sort order changed: {listed}"
            alpha_row = listed[0]
            for key in ("created_at", "updated_at", "last_activity_at"):
                assert alpha_row.get(key), (key, alpha_row)
            assert alpha_row["last_activity_at"] == "2099-01-01T10:06:00Z", alpha_row
            assert alpha_row["last_activity_at"] > alpha_row["updated_at"], alpha_row

            # Project-scoped `next --json`
            proj_next = json.loads(cli("next", "--json").stdout)
            assert proj_next["scope"] == "project"
            assert [t["id"] for t in proj_next["tasks"]] == ["alpha", "beta"], proj_next["tasks"]
            assert proj_next["tasks"][0]["last_activity_at"] == "2099-01-01T10:06:00Z", proj_next["tasks"][0]
            assert proj_next["tasks"][1]["created_at"] and proj_next["tasks"][1]["updated_at"], proj_next["tasks"][1]

            # Global-scoped `next --json` (outside any git repo)
            glob_next = json.loads(cli("next", "--json", cwd=tmp).stdout)
            assert glob_next["scope"] == "global"
            assert [t["id"] for t in glob_next["tasks"]] == ["alpha", "beta"], glob_next["tasks"]
            assert glob_next["tasks"][0]["last_activity_at"] == "2099-01-01T10:06:00Z", glob_next["tasks"][0]

            # Task-scoped `next alpha --json`
            task_next = json.loads(cli("next", "alpha", "--json").stdout)
            assert task_next["last_activity_at"] == "2099-01-01T10:06:00Z", task_next
            assert task_next["context"]["dashboard_url"] is None
            assert task_next["context"]["active_workers"] == []

            # ------------------------------------------------------------------
            # 2. Diagnostics across states + parallel confirmed `hc` workers + zero internal leakage
            # ------------------------------------------------------------------
            # Waiting state (open clarify question)
            cli("clarify", "start", "beta")
            cli("clarify", "save", "beta", "--context", "CSV columns", "--question", "Include archived tasks?")
            st_wait = json.loads(cli("task", "status", "beta", "--details", "--json").stdout)
            assert st_wait["state"] == "waiting", st_wait["display_status"]
            assert st_wait["dashboard_url"] is None
            assert st_wait["active_workers"] == []
            assert st_wait["diagnostics"]["needs_inspection"] is False
            assert st_wait["attempts"] == []

            # Running state with 2 parallel confirmed `hc` workers + 1 tampered/unconfirmed worker
            proc1 = cleanup.enter_context(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]))
            proc2 = cleanup.enter_context(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]))
            proc3 = cleanup.enter_context(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]))
            cleanup.callback(proc1.kill)
            cleanup.callback(proc2.kill)
            cleanup.callback(proc3.kill)

            fake_hc_root = sdir / "fake-hc"
            att_w1 = db.insert_attempt(
                ref_alpha.pk,
                stage="build",
                subkey="phase-1",
                role="implementer",
                provider="codex",
                model="gpt-5.4-mini",
                status="running",
                started_at="2099-01-01T11:00:00Z",
                log_path=str(ref_alpha.task_dir / "logs" / "w1.log"),
                worker_pid=proc1.pid,
                assignment={"version": 11, "schema": "phase", "scope": "build", "subkey": "phase-1", "before_head": "abc"},
            )
            att_w2 = db.insert_attempt(
                ref_alpha.pk,
                stage="build",
                subkey="phase-2",
                role="implementer",
                provider="codex",
                model="gpt-5.4-mini",
                status="running",
                started_at="2099-01-01T11:01:00Z",
                log_path=str(ref_alpha.task_dir / "logs" / "w2.log"),
                worker_pid=proc2.pid,
                assignment={"version": 11, "schema": "phase", "scope": "build", "subkey": "phase-2", "before_head": "abc"},
            )
            att_w3 = db.insert_attempt(
                ref_alpha.pk,
                stage="review",
                subkey="reviewer-1",
                role="reviewer",
                provider="codex",
                model="gpt-5.4",
                status="running",
                started_at="2099-01-01T11:02:00Z",
                log_path=str(ref_alpha.task_dir / "logs" / "w3.log"),
                worker_pid=proc3.pid,
                assignment={"version": 11, "schema": "review", "scope": "review", "subkey": "reviewer-1", "before_head": "abc"},
            )
            make_fake_worker_hc_terminal(fake_hc_root, ref_alpha, att_w1, address="t1", proc=proc1, nonce="nonce-secret-1111")
            make_fake_worker_hc_terminal(fake_hc_root, ref_alpha, att_w2, address="t2", proc=proc2, nonce="nonce-secret-2222")
            make_fake_worker_hc_terminal(
                fake_hc_root,
                ref_alpha,
                att_w3,
                address="t3",
                proc=proc3,
                nonce="nonce-secret-3333",
                tamper_ready_nonce="mismatched-nonce",
            )

            st_run = json.loads(cli("task", "status", "alpha", "--details", "--json").stdout)
            workers_by_id = {w["attempt_id"]: w for w in st_run["active_workers"]}
            assert set(workers_by_id.keys()) == {att_w1["id"], att_w2["id"], att_w3["id"]}, workers_by_id
            assert workers_by_id[att_w1["id"]]["terminal"] == "t1", workers_by_id[att_w1["id"]]
            assert workers_by_id[att_w2["id"]]["terminal"] == "t2", workers_by_id[att_w2["id"]]
            # Tampered ready.json MUST NOT claim an unconfirmed terminal address
            assert workers_by_id[att_w3["id"]]["terminal"] is None, workers_by_id[att_w3["id"]]

            # Verify attempts list contains applied done attempt + all 3 active attempts, with zero internal leakage
            atts_by_id = {a["id"]: a for a in st_run["attempts"]}
            assert atts_by_id[att_done["id"]]["applied"] is True
            assert atts_by_id[att_done["id"]]["applied_at"] == "2099-01-01T10:06:00Z"
            assert atts_by_id[att_w1["id"]]["terminal"] == "t1" and atts_by_id[att_w1["id"]]["alive"] is True
            assert atts_by_id[att_w2["id"]]["terminal"] == "t2" and atts_by_id[att_w2["id"]]["alive"] is True
            assert atts_by_id[att_w3["id"]]["terminal"] is None

            forbidden_keys = {
                "result_json",
                "assignment_json",
                "owner_pid",
                "owner_start_token",
                "worker_pid",
                "worker_pgid",
                "worker_start_token",
                "nonce",
                "core_id",
                "session_id",
            }
            serialized_diag = json.dumps(
                {"attempts": st_run["attempts"], "active_workers": st_run["active_workers"], "diagnostics": st_run["diagnostics"]}
            )
            assert "DO_NOT_LEAK_RESULT_JSON" not in serialized_diag
            assert "nonce-secret-" not in serialized_diag
            for rec in (*st_run["attempts"], *st_run["active_workers"]):
                assert not (forbidden_keys & set(rec.keys())), f"Leaked internal keys: {forbidden_keys & set(rec.keys())}"

            # When hc is offline, confirmed terminals drop to None
            st_offline = json.loads(
                cli("task", "status", "alpha", "--details", "--json", env={"RUNWELD_TEST_HC_OFFLINE": "1"}).stdout
            )
            assert all(w["terminal"] is None for w in st_offline["active_workers"]), st_offline["active_workers"]

            # Clean up fake workers
            for p in (proc1, proc2, proc3):
                p.kill()
                p.wait(timeout=5)
            for att in (att_w1, att_w2, att_w3):
                db.finish_attempt(att["id"], status="stopped", error="stopped by user")

            # Blocked / needs_inspection state + stale superseding
            write_run_status(
                ref_beta,
                {"outcome": "failed", "step": "clarify save", "needs_inspection": True, "error": "Uncertain worktree edit"},
            )
            st_blocked = json.loads(cli("task", "status", "beta", "--details", "--json").stdout)
            assert st_blocked["state"] == "blocked", st_blocked["display_status"]
            assert st_blocked["diagnostics"]["needs_inspection"] is True, st_blocked["diagnostics"]
            assert "Uncertain worktree edit" in st_blocked["diagnostics"]["inspection"]["error"], st_blocked["diagnostics"]
            assert "--clear-blocker" in st_blocked["diagnostics"]["next_action"], st_blocked["diagnostics"]

            # Advancing checkpoint supersedes old needs_inspection
            cli(
                "clarify",
                "save",
                "beta",
                "--clear-questions",
                "--answer",
                "Exclude archived tasks",
                "--result",
                "Active tasks only",
            )
            st_cleared = json.loads(cli("task", "status", "beta", "--details", "--json").stdout)
            assert st_cleared["diagnostics"]["needs_inspection"] is False, st_cleared["diagnostics"]

            # Advance to a clean stage and verify `stopped` state diagnostics
            cli("approve", "beta", "--by", "Oleg", "--words", "Scope confirmed")
            write_run_status(ref_beta, {"outcome": "stopped", "step": "spec draft"})
            st_stopped = json.loads(cli("task", "status", "beta", "--details", "--json").stdout)
            assert st_stopped["state"] == "idle", st_stopped["display_status"]
            assert st_stopped["diagnostics"]["runtime_outcome"] == "stopped", st_stopped["diagnostics"]

            # ------------------------------------------------------------------
            # 3. `--detach` with UI stopped vs UI running, plus `start_unconfirmed`
            # ------------------------------------------------------------------
            fake_runner = tmp / "fake-codex"
            fake_runner.write_text(
                "#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            fake_runner.chmod(fake_runner.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            t_det = json.loads(cli("task", "start", "detach-ui", "--goal", "Test detach output", "--json").stdout)
            ref_det = resolve_task_ref(task_id="detach-ui", cwd=Path(t_det["worktree"]))
            complete_clarify("detach-ui", result="Exercise detached Planner progress.", cwd=repo, state_dir=sdir)

            # Skip prototype with --detach while UI is STOPPED -> dashboard_url must be null
            skip_det = json.loads(
                cli(
                    "skip",
                    "detach-ui",
                    "--by",
                    "Oleg",
                    "--words",
                    "skip prototype",
                    "--detach",
                    "--runner-bin",
                    f"codex={fake_runner}",
                    "--json",
                ).stdout
            )
            assert skip_det["ok"] is True, skip_det
            assert skip_det["dashboard_url"] is None, skip_det
            assert skip_det["run"]["outcome"] == "started", skip_det["run"]
            assert skip_det["run"]["dashboard_url"] is None, skip_det["run"]
            assert (
                isinstance(skip_det["run"]["active_workers"], list) and len(skip_det["run"]["active_workers"]) >= 1
            ), skip_det["run"]
            assert skip_det["run"]["active_workers"][0]["terminal"], skip_det["run"]["active_workers"]

            # Stop the detached task before testing running UI + start_unconfirmed
            cli("stop", "detach-ui", "--json")

            # Start read-only UI on an ephemeral port and verify live `dashboard_url` everywhere
            ui_started = json.loads(cli("ui", "start", "--port", "0", "--json").stdout)
            assert ui_started["running"] is True and ui_started["url"], ui_started
            expected_prefix = f"{ui_started['url']}/?project="

            st_ui = json.loads(cli("task", "status", "detach-ui", "--details", "--json").stdout)
            assert isinstance(st_ui["dashboard_url"], str) and st_ui["dashboard_url"].startswith(expected_prefix), st_ui
            assert "task=detach-ui" in st_ui["dashboard_url"], st_ui["dashboard_url"]

            # Test `start_unconfirmed` via `wait_seconds=0.0` while UI is running -> includes live dashboard_url + active_workers list
            unconfirmed = run_supervised(
                ref_det,
                detach=True,
                runner_bins={"codex": str(fake_runner)},
                wait_seconds=0.0,
            )
            assert unconfirmed["ok"] is False and unconfirmed["outcome"] == "start_unconfirmed", unconfirmed
            assert (
                isinstance(unconfirmed["dashboard_url"], str)
                and unconfirmed["dashboard_url"].startswith(expected_prefix)
            ), unconfirmed
            assert isinstance(unconfirmed["active_workers"], list), unconfirmed

            # Test `run --detach` on a clean task while UI is running -> includes live dashboard_url + confirmed active_workers[]
            cli("stop", "detach-ui", "--json")
            cli("task", "start", "detach-ui-live", "--goal", "Test run detach with live UI", "--json")
            complete_clarify("detach-ui-live", result="Exercise detached Planner progress.", cwd=repo, state_dir=sdir)
            cli("prototype", "skip", "detach-ui-live", "--by", "Oleg", "--words", "skip prototype")
            run_det = json.loads(
                cli(
                    "run",
                    "detach-ui-live",
                    "--detach",
                    "--runner-bin",
                    f"codex={fake_runner}",
                    "--json",
                ).stdout
            )
            assert run_det["ok"] is True and run_det["outcome"] == "started", run_det
            assert (
                isinstance(run_det["dashboard_url"], str) and run_det["dashboard_url"].startswith(expected_prefix)
            ), run_det
            assert "task=detach-ui-live" in run_det["dashboard_url"], run_det["dashboard_url"]
            assert len(run_det["active_workers"]) >= 1 and run_det["active_workers"][0]["terminal"], run_det["active_workers"]

            cli("stop", "detach-ui-live", "--json")


if __name__ == "__main__":
    unittest.main()
