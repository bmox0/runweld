#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path("test/cli").resolve()))
from v8_helpers import REPO_ROOT, clean_env, make_repo, onboard_repo, run_cli

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    prefix = tmp / "prefix"
    subprocess.run(
        [str(REPO_ROOT / "scripts" / "install-runweld"), "--prefix", str(prefix)],
        env=clean_env(),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    installed = prefix / "bin" / "runweld"
    assert installed.is_file()

    # Verify package_repo_root() / "install.sh" resolves to an existing install.sh
    # both in the source checkout AND inside the installed release under --prefix
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from runweld.guides.loader import package_repo_root; "
        "print(package_repo_root() / 'install.sh')"
    )
    src_installer = Path(
        subprocess.run(
            [sys.executable, "-B", "-c", probe, str(REPO_ROOT / "src")],
            env=clean_env(),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()
    )
    assert src_installer.is_file() and src_installer.resolve() == (REPO_ROOT / "install.sh").resolve()

    rel_id = (prefix / "lib" / "runweld" / "current").read_text(encoding="utf-8").strip()
    rel_root = (prefix / "lib" / "runweld" / "releases" / rel_id).resolve()
    inst_installer = Path(
        subprocess.run(
            [sys.executable, "-B", "-c", probe, str(rel_root / "src")],
            env=clean_env(),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()
    )
    assert inst_installer.is_file() and inst_installer.resolve() == (rel_root / "install.sh").resolve()

    # Run outside repo: --version, help, help guide, help role, next
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    ver = run_cli(["--version"], cwd=tmp, binary=installed, check=True)
    assert ver.stdout.strip() == f"runweld {version}", ver.stdout
    h = run_cli(["help"], cwd=tmp, binary=installed, check=True)
    assert "Base commands (6):" in h.stdout and "Workflow stages (9" in h.stdout
    g = run_cli(["help", "guide", "tdd"], cwd=tmp, binary=installed, check=True)
    assert len(g.stdout) > 100
    r = run_cli(["help", "role", "implementer"], cwd=tmp, binary=installed, check=True)
    assert len(r.stdout) > 100
    out_next = json.loads(run_cli(["next", "--json"], cwd=tmp, binary=installed, check=True).stdout)
    assert out_next["scope"] == "none"

    # Browser helper passthrough via installed release assets
    br = run_cli(["review", "verify", "browser", "help"], cwd=tmp, binary=installed, check=True)
    assert "goto" in br.stdout or "up" in br.stdout

    # Onboard and launch a task using the installed binary
    repo = make_repo(tmp)
    onboard_repo(repo, binary=installed)
    started = json.loads(
        run_cli(["task", "start", "hello-v8", "--goal", "Verify installed binary", "--json"], cwd=repo, binary=installed, check=True).stdout
    )
    assert started["stage"] == "grill"
    nxt = run_cli(["next", "hello-v8", "--details"], cwd=repo, binary=installed, check=True)
    assert "Current stage instructions" in nxt.stdout
    assert "# Grill" in nxt.stdout

print("ok")
PY
