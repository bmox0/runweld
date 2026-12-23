"""Shared helpers for Runweld Global Factory CLI tests."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPERS_DIR = Path(__file__).resolve().parent
FAKE_HC_PATH = (HELPERS_DIR / "fake_hc.py").resolve()
DISABLED_HERDR_PATH = (HELPERS_DIR / "disabled-herdr").resolve()
BIN_RUNWELD = REPO_ROOT / "bin" / "runweld"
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


def complete_clarify(
    task_id: str | None = None, *, result: str, cwd: Path,
    state_dir: Path | None = None, binary: Path = BIN_RUNWELD,
) -> None:
    selector = [task_id] if task_id else []
    options = dict(cwd=cwd, state_dir=state_dir, binary=binary, check=True)
    run_cli(["clarify", "start", *selector], **options)
    run_cli(["clarify", "done", *selector, "--result", result,
             "--by", "Fixture", "--words", "Confirmed task intent"], **options)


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
