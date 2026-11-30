"""Shared helpers for Runweld v8 CLI tests."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_RUNWELD = REPO_ROOT / "bin" / "runweld"


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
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
        if k.startswith("HERDR_"):
            env.pop(k, None)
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
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(binary), *args],
        cwd=str(cwd),
        env=clean_env(env),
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


def onboard_repo(repo: Path, *, binary: Path = BIN_RUNWELD, finish_how: str = "ff-only") -> None:
    run_cli(
        [
            "onboard",
            "apply",
            "--primary-provider",
            "openai",
            "--primary-model",
            "gpt-5",
            "--secondary-provider",
            "openai",
            "--secondary-model",
            "gpt-5-mini",
            "--port",
            "--data-dir",
            "--finish-how",
            finish_how,
            "--finish-target",
            "main",
            "--delete-backups",
        ],
        cwd=repo,
        binary=binary,
        check=True,
    )
    git_run(["add", "AGENTS.md", ".gitignore", "runweld.lock"], cwd=repo)
    git_run(["commit", "-m", "chore: onboard runweld"], cwd=repo)
