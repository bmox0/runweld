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

    # Run outside repo: --version, help, help guide, help role, next
    ver = run_cli(["--version"], cwd=tmp, binary=installed, check=True)
    assert "8.0.0" in ver.stdout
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
