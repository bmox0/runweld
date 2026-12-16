"""Shared helpers for Runweld v9 Global Factory CLI tests."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_RUNWELD = REPO_ROOT / "bin" / "runweld"
os.environ["RUNWELD_HC_BIN"] = str(Path(__file__).with_name("fake_hc.py").resolve())
os.environ["RUNWELD_HERDR_BIN"] = str(Path(__file__).with_name("disabled-herdr").resolve())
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
    run_cli(
        [
            "factory",
            "init",
            name,
            str(fdir),
            "--primary-provider",
            "openai",
            "--primary-model",
            "gpt-5",
            "--secondary-provider",
            "openai",
            "--secondary-model",
            "gpt-5-mini",
        ],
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
