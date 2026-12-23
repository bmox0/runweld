"""Shared helpers for Runweld Global Factory CLI tests."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from types import SimpleNamespace
from typing import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPERS_DIR = Path(__file__).resolve().parent
FAKE_HC_PATH = (HELPERS_DIR / "fake_hc.py").resolve()
DISABLED_HERDR_PATH = (HELPERS_DIR / "disabled-herdr").resolve()
BIN_RUNWELD = REPO_ROOT / "bin" / "runweld"
_IN_PROCESS_LOCK = threading.RLock()
os.environ["RUNWELD_HC_BIN"] = str(FAKE_HC_PATH)
os.environ["RUNWELD_HERDR_BIN"] = str(DISABLED_HERDR_PATH)
os.environ.setdefault("RUNWELD_DISABLE_FINAL_REPORT_WAKE", "1")
os.environ.pop("RUNWELD_SUPERVISOR_REQUEST", None)


def clean_env(extra: dict[str, str] | None = None, *, state_dir: Path | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    env.pop("PYTHONPATH", None)
    for k in list(env):
        if k.startswith("HERDR_") or k == "RUNWELD_SUPERVISOR_REQUEST":
            env.pop(k, None)
    if state_dir is not None:
        env["RUNWELD_STATE_DIR"] = str(state_dir)
    if extra:
        env.update(extra)
    return env


def run_cli(
    args: list[str],
    *,
    cwd: Path,
    binary: Path = BIN_RUNWELD,
    check: bool = False,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(binary), *args],
        cwd=str(cwd),
        env=clean_env(env, state_dir=state_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"CLI failed (exit {proc.returncode}): {binary} {' '.join(args)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _can_run_in_process(binary: Path) -> bool:
    try:
        return binary.resolve() == BIN_RUNWELD.resolve()
    except OSError:
        return binary == BIN_RUNWELD


def _ensure_src_on_path() -> None:
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)


def _apply_env(target: dict[str, str]) -> None:
    for key in list(os.environ):
        if key not in target:
            os.environ.pop(key, None)
    for key, val in target.items():
        if os.environ.get(key) != val:
            os.environ[key] = val


def _flush_inbox_wake() -> None:
    from runweld.engine.supervisor import wake_inbox_daemon
    from runweld.state import db

    if db.consume_inbox_wake_needed():
        wake_inbox_daemon()


def _format_in_process_failure(
    binary: Path,
    cmd_desc: str,
    exit_code: int,
    stdout: str,
    stderr: str,
) -> AssertionError:
    return AssertionError(
        f"CLI failed (exit {exit_code}): {binary} {cmd_desc}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )


@contextlib.contextmanager
def _in_process_cli_context(
    *,
    cwd: Path,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> Iterator[tuple[io.StringIO, io.StringIO]]:
    with _IN_PROCESS_LOCK:
        _ensure_src_on_path()
        prev_env = os.environ.copy()
        prev_cwd = os.getcwd()
        target_env = clean_env(env, state_dir=state_dir)
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        _apply_env(target_env)
        os.chdir(cwd)
        try:
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                yield stdout_buf, stderr_buf
        finally:
            os.chdir(prev_cwd)
            _apply_env(prev_env)


def complete_clarify(
    task_id: str | None = None, *, result: str, cwd: Path,
    state_dir: Path | None = None, binary: Path = BIN_RUNWELD,
) -> None:
    if not _can_run_in_process(binary):
        selector = [task_id] if task_id else []
        options = dict(cwd=cwd, state_dir=state_dir, binary=binary, check=True)
        run_cli(["clarify", "start", *selector], **options)
        run_cli(["clarify", "done", *selector, "--result", result,
                 "--by", "Fixture", "--words", "Confirmed task intent"], **options)
        return

    with _in_process_cli_context(cwd=cwd, state_dir=state_dir) as (stdout_buf, stderr_buf):
        from runweld.errors import RunweldError
        from runweld.state import db
        from runweld.workflow.common import resolve_task
        from runweld.workflow.discovery import clarify_done, clarify_start

        try:
            with db.transaction():
                task_ref = resolve_task(SimpleNamespace(id=task_id, project=None, factory=None))
                resolved_factory = task_ref.project.factory.name
                resolved_project = task_ref.project.slug
                resolved_id = task_ref.task_id
                clarify_start(
                    SimpleNamespace(id=resolved_id, project=resolved_project, factory=resolved_factory)
                )
                clarify_done(
                    SimpleNamespace(
                        id=resolved_id,
                        project=resolved_project,
                        factory=resolved_factory,
                        result=result,
                        by="Fixture",
                        words="Confirmed task intent",
                    )
                )
            _flush_inbox_wake()
        except RunweldError as exc:
            raise _format_in_process_failure(
                binary,
                f"clarify {task_id or ''}".strip(),
                exc.exit_code,
                stdout_buf.getvalue(),
                stderr_buf.getvalue() + exc.format(),
            ) from None


def satisfy_baseline(
    task_id: str | None = None,
    *,
    cwd: Path,
    state_dir: Path | None = None,
    binary: Path = BIN_RUNWELD,
    env: dict[str, str] | None = None,
    project: str | None = None,
) -> dict:
    """Record every pending baseline step as passed (or not_applicable) for tests exercising Iron Gate #1."""
    if not _can_run_in_process(binary):
        selector = [task_id] if task_id else []
        if project:
            selector.extend(["-p", project])
        status_proc = run_cli(
            ["plan", "baseline", "status", *selector, "--json"],
            cwd=cwd,
            binary=binary,
            state_dir=state_dir,
            env=env,
            check=True,
        )
        bl = json.loads(status_proc.stdout)["baseline"]
        env_json = json.dumps(bl["env"])
        base_sha = bl.get("base_sha") or ""
        for step in bl.get("steps") or []:
            if not step.get("needs_run"):
                continue
            st_val = "not_applicable" if not step.get("applicable", True) else "passed"
            cmd = [
                "plan", "baseline", "record", *selector,
                "--step", step["id"],
                "--status", st_val,
                "--env-json", env_json,
                "--json",
            ]
            if base_sha:
                cmd.extend(["--base", base_sha])
            run_cli(cmd, cwd=cwd, binary=binary, state_dir=state_dir, env=env, check=True)
        return json.loads(
            run_cli(
                ["plan", "baseline", "status", *selector, "--json"],
                cwd=cwd,
                binary=binary,
                state_dir=state_dir,
                env=env,
                check=True,
            ).stdout
        )["baseline"]

    with _in_process_cli_context(cwd=cwd, state_dir=state_dir, env=env) as (stdout_buf, stderr_buf):
        from runweld.errors import RunweldError
        from runweld.state import db
        from runweld.state.store import load_state, read_task_run_toml
        from runweld.workflow.baseline import baseline_record, baseline_status, evaluate_task_baseline
        from runweld.workflow.common import resolve_task

        status_args = SimpleNamespace(id=task_id, project=project, factory=None, json=True)
        try:
            task_ref = resolve_task(status_args)
            resolved_factory = task_ref.project.factory.name
            resolved_project = task_ref.project.slug
            resolved_id = task_ref.task_id
            resolved_status_args = SimpleNamespace(
                id=resolved_id, project=resolved_project, factory=resolved_factory, json=True
            )
            bl = baseline_status(resolved_status_args).data["baseline"]
            pending = [step for step in (bl.get("steps") or []) if step.get("needs_run")]
            if not pending:
                return bl
            env_json = json.dumps(bl["env"])
            base_sha = bl.get("base_sha") or None
            with db.transaction():
                for step in pending:
                    st_val = "not_applicable" if not step.get("applicable", True) else "passed"
                    baseline_record(
                        SimpleNamespace(
                            id=resolved_id,
                            project=resolved_project,
                            factory=resolved_factory,
                            step=step["id"],
                            status=st_val,
                            env_json=env_json,
                            base=base_sha,
                            json=True,
                        )
                    )
            _flush_inbox_wake()
            st = load_state(task_ref)
            live_run, _ = read_task_run_toml(task_ref.task_dir, fallback=st["run"], allow_pending=True)
            return evaluate_task_baseline(st, live_run, probe_tools=False, env_fingerprint=bl["env"])
        except RunweldError as exc:
            raise _format_in_process_failure(
                binary,
                f"plan baseline {task_id or ''}".strip(),
                exc.exit_code,
                stdout_buf.getvalue(),
                stderr_buf.getvalue() + exc.format(),
            ) from None


def write_run_contract(task_dir: Path, *, phase_checks: dict, verification: dict | None = None,
                       rationales: dict | None = None) -> None:
    path = task_dir / "run.toml"
    draft = path.read_text()
    for name, entries in (("checks.phases", phase_checks), ("checks.rationale", rationales or {})):
        header = f"[{name}]\n"
        assert draft.count(header) == 1, draft
        draft = draft.replace(header, header + "".join(
            f'"{n}" = {json.dumps(value)}\n' for n, value in entries.items()
        ))
    for n, scenario in (verification or {}).items():
        draft += f'\n[verification."{n}"]\n' + "".join(
            f"{key} = {json.dumps(value)}\n" for key, value in scenario.items()
        )
    tomllib.loads(draft)
    path.write_text(draft)


def verification_steps(task_dir: Path, case: int, *, run: dict, outcome: str = "passed",
                       detail: str | None = None, capture: Path | None = None) -> list[dict]:
    scenario = run["verification"][str(case)]
    artifacts = task_dir / "artifacts"
    captures = Path(tempfile.mkdtemp(prefix=f"done-{case}-", dir=artifacts))
    descriptions = {"setup": scenario["setup"], "action": scenario["action"], **{
        f"interaction-{n}": interaction for n, interaction in enumerate(scenario["interactions"], 1)
    }, "expected": scenario["expected"], "cleanup": scenario["cleanup"]}
    steps = []
    for step, description in descriptions.items():
        result = {"step": step, "outcome": outcome if step == "expected" else "passed"}
        if result["outcome"] != "not-reached":
            if step == "expected" and capture is not None:
                evidence = capture
            else:
                evidence = captures / f"{step}.txt"
                evidence.write_text(f"Done {case}, {step}: {description}\n")
            result["capture"] = str(evidence)
        if step == "expected" and detail is not None:
            result["detail"] = detail
        steps.append(result)
    return steps


def git_run(args: list[str], *, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def init_state_env(tmp: Path) -> Path:
    sdir = (tmp / "runweld-state").resolve()
    sdir.mkdir(parents=True, exist_ok=True)
    os.environ["RUNWELD_STATE_DIR"] = str(sdir)
    return sdir


def make_repo(tmp: Path, name: str = "project") -> Path:
    repo = tmp / name
    repo.mkdir()
    git_run(["init", "-b", "main"], cwd=repo)
    (repo / "README.md").write_text("# Sample Project\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    for sname in ("check", "test"):
        p = repo / "scripts" / sname
        p.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    git_run(["add", "."], cwd=repo)
    git_run(["commit", "-m", "initial"], cwd=repo)
    return repo


def init_factory(
    tmp: Path,
    name: str = "work",
    *,
    binary: Path = BIN_RUNWELD,
    state_dir: Path | None = None,
) -> Path:
    fdir = (tmp / f"{name}-factory").resolve()
    if not _can_run_in_process(binary):
        run_cli(["factory", "init", name, str(fdir)], cwd=tmp, binary=binary, state_dir=state_dir, check=True)
        run_cli(
            ["profile", "add", "fixture", "--factory", name,
             "--primary", "gpt-5", "--primary-provider", "openai",
             "--secondary", "gpt-5-mini", "--secondary-provider", "openai"],
            cwd=tmp,
            binary=binary,
            state_dir=state_dir,
            check=True,
        )
        return fdir

    with _in_process_cli_context(cwd=tmp, state_dir=state_dir) as (stdout_buf, stderr_buf):
        from runweld.cli.commands.factory import cmd_factory_init
        from runweld.cli.commands.runtime_ops import cmd_profile_add
        from runweld.errors import RunweldError
        from runweld.state import db

        try:
            with db.transaction():
                rc = cmd_factory_init(
                    SimpleNamespace(name=name, path=str(fdir), remote=None, git=False, json=False)
                )
                if rc:
                    raise _format_in_process_failure(
                        binary, f"factory init {name} {fdir}", rc, stdout_buf.getvalue(), stderr_buf.getvalue()
                    )
                rc = cmd_profile_add(
                    SimpleNamespace(
                        factory=name,
                        name="fixture",
                        primary="gpt-5",
                        primary_provider="openai",
                        primary_effort=None,
                        secondary="gpt-5-mini",
                        secondary_provider="openai",
                        secondary_effort=None,
                        json=False,
                    )
                )
                if rc:
                    raise _format_in_process_failure(
                        binary, f"profile add fixture --factory {name}", rc, stdout_buf.getvalue(), stderr_buf.getvalue()
                    )
            _flush_inbox_wake()
        except RunweldError as exc:
            raise _format_in_process_failure(
                binary,
                f"factory init {name}",
                exc.exit_code,
                stdout_buf.getvalue(),
                stderr_buf.getvalue() + exc.format(),
            ) from None
    return fdir


def onboard_repo(
    repo: Path,
    *,
    factory_name: str = "work",
    slug: str | None = None,
    binary: Path = BIN_RUNWELD,
    finish_how: str = "ff-only",
    state_dir: Path | None = None,
) -> Path:
    """Ensure a factory exists and onboard `repo` with ZERO files written inside `repo`."""
    tmp = repo.parent
    fdir = (tmp / f"{factory_name}-factory").resolve()
    if not (fdir / "factory.toml").is_file():
        init_factory(tmp, factory_name, binary=binary, state_dir=state_dir)
    if not _can_run_in_process(binary):
        cmd = [
            "project",
            "onboard",
            "--factory",
            factory_name,
            "--profile",
            "fixture",
            "--port",
            "--data-dir",
            "--finish-how",
            finish_how,
            "--finish-target",
            "main",
            "--delete-backups",
        ]
        if slug:
            cmd.extend(["--slug", slug])
        run_cli(cmd, cwd=repo, binary=binary, state_dir=state_dir, check=True)
    else:
        with _in_process_cli_context(cwd=repo, state_dir=state_dir) as (stdout_buf, stderr_buf):
            from runweld.cli.commands.factory import cmd_project_onboard
            from runweld.errors import RunweldError
            from runweld.state import db

            try:
                with db.transaction():
                    rc = cmd_project_onboard(
                        SimpleNamespace(
                            factory=factory_name,
                            slug=slug,
                            check=False,
                            json=False,
                            profile="fixture",
                            capability=None,
                            phase_check=None,
                            full_check=None,
                            required_check=None,
                            no_required_checks=False,
                            build=None,
                            port=True,
                            data_dir=True,
                            workspace=None,
                            env_file=None,
                            no_env_files=False,
                            dev=None,
                            url=None,
                            e2e=None,
                            setup=None,
                            no_setup=False,
                            finish_how=finish_how,
                            finish_target="main",
                            delete_backups=True,
                            delete_branch=None,
                        )
                    )
                    if rc:
                        raise _format_in_process_failure(
                            binary,
                            f"project onboard --factory {factory_name}",
                            rc,
                            stdout_buf.getvalue(),
                            stderr_buf.getvalue(),
                        )
                _flush_inbox_wake()
            except RunweldError as exc:
                raise _format_in_process_failure(
                    binary,
                    f"project onboard --factory {factory_name}",
                    exc.exit_code,
                    stdout_buf.getvalue(),
                    stderr_buf.getvalue() + exc.format(),
                ) from None
    # Zero-footprint invariant: target repo MUST remain completely untouched!
    assert git_run(["status", "--porcelain"], cwd=repo) == ""
    assert not (repo / "runweld.lock").exists()
    assert not (repo / ".runweld").exists()
    return fdir


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _any_report_lock_held(state_dir: Path) -> bool:
    if not state_dir.is_dir():
        return False
    for lock_path in list(state_dir.rglob(".final-report.lock")):
        try:
            with lock_path.open("a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                finally:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_UN)
                    except OSError:
                        pass
        except OSError:
            continue
    return False


def _has_active_final_report(state_dir: Path) -> bool:
    if not state_dir.is_dir():
        return False
    for fr_path in list(state_dir.rglob("final-report.json")):
        try:
            doc = json.loads(fr_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and doc.get("status") in ("pending", "generating"):
            return True
    return False


def stop_test_runtime(cwd: Path, state_dir: Path) -> None:
    """Stop daemon, detached final-report drivers, and fake-hc workers before tempdir cleanup."""
    run_cli(["daemon", "stop"], cwd=cwd, state_dir=state_dir, check=False)

    def _collect_live_pids() -> tuple[list[int], bool]:
        pids: set[int] = set()
        pending_hc = False
        if state_dir.is_dir():
            for meta_path in list(state_dir.rglob(".final-report-driver.json")):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    pid = int(meta.get("pid") or 0)
                    token = meta.get("token")
                except (OSError, ValueError, TypeError):
                    continue
                if pid <= 0:
                    continue
                if token:
                    try:
                        from runweld.state import db as _db

                        if not _db.pid_matches(pid, str(token)):
                            continue
                    except Exception:
                        if not _pid_alive(pid):
                            continue
                elif not _pid_alive(pid):
                    continue
                pids.add(pid)
            hc_dir = state_dir / "fake-hc"
            if hc_dir.is_dir():
                for meta_path in list(hc_dir.glob("t*.json")):
                    if meta_path.with_suffix(".exit").exists():
                        continue
                    pending_hc = True
                    try:
                        pid = int(json.loads(meta_path.read_text(encoding="utf-8")).get("pid") or 0)
                    except (OSError, ValueError, TypeError):
                        continue
                    if _pid_alive(pid):
                        pids.add(pid)
        return sorted(pids), pending_hc

    deadline = time.monotonic() + 5.0
    # Give any just-forked final-report subprocess a window to either exit or publish its PID under parallel test load
    grace_until = time.monotonic() + (1.5 if _has_active_final_report(state_dir) else 0.0)
    signaled: set[int] = set()
    while time.monotonic() < deadline:
        live, pending_hc = _collect_live_pids()
        locked = _any_report_lock_held(state_dir)
        if not live and not pending_hc and not locked:
            if time.monotonic() >= grace_until or not _has_active_final_report(state_dir):
                return
        for pid in live:
            if pid not in signaled:
                signaled.add(pid)
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        time.sleep(0.05)
    live, _ = _collect_live_pids()
    for pid in live:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    wait_until = time.monotonic() + 0.5
    while time.monotonic() < wait_until:
        live, pending_hc = _collect_live_pids()
        if not live and not pending_hc and not _any_report_lock_held(state_dir):
            return
        time.sleep(0.02)
