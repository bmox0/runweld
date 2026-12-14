#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path("test/cli").resolve()))
from v9_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    sdir = init_state_env(tmp)
    repo = make_repo(tmp)
    onboard_repo(repo, state_dir=sdir)

    # Task 1: add rule `+ auth#login`
    t1 = json.loads(run_cli(["task", "start", "add-auth", "--goal", "Add auth", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    tree1, tdir1 = Path(t1["worktree"]), Path(t1["task_dir"])
    assert t1["stage"] == "clarify"
    run_cli(["clarify", "skip", "--by", "Oleg", "--words", "skip clarify"], cwd=tree1, state_dir=sdir, check=True)
    run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip prototype"], cwd=tree1, state_dir=sdir, check=True)
    run_cli(["spec", "start"], cwd=tree1, state_dir=sdir, check=True)
    # Missing About: on new area -> must fail
    (tdir1 / "spec.md").write_text("# Auth\n\n## Why\nSecurity.\n\n## Spec\n+ auth#login\nRequire password.\nWhy: Protect accounts.\nDone: Invalid password rejected.\n", encoding="utf-8")
    assert "bad-spec" in run_cli(["spec", "check"], cwd=tree1, state_dir=sdir).stderr
    # Add About: -> passes check & approve
    (tdir1 / "spec.md").write_text("# Auth\n\n## Why\nSecurity.\n\n## Spec\n+ auth#login\nAbout: Authentication rules\nRequire password.\nWhy: Protect accounts.\nDone: Invalid password rejected.\n", encoding="utf-8")
    run_cli(["spec", "check"], cwd=tree1, state_dir=sdir, check=True)
    # `spec apply` MUST refuse before `review` stage!
    assert "wrong-stage" in run_cli(["spec", "apply"], cwd=tree1, state_dir=sdir).stderr
    run_cli(["spec", "approve", "--by", "Oleg", "--words", "ok"], cwd=tree1, state_dir=sdir, check=True)

    # Plan -> Build -> Review (applies docs/spec/auth.md and archive inside target repo!)
    run_cli(["plan", "start"], cwd=tree1, state_dir=sdir, check=True)
    (tdir1 / "plan.md").write_text("# Auth\n\nGate: small\n\n## Phases\n\n### Phase 1: Auth\nTerritory: src/auth.py\nWaits: none\n\n## Done\n\n1. Password checked — you check\n", encoding="utf-8")
    run_cli(["plan", "compile"], cwd=tree1, state_dir=sdir, check=True)
    (tdir1 / "summary.md").write_text("Add src/auth.py.\n", encoding="utf-8")
    rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)["revision"]
    run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree1, state_dir=sdir, check=True)
    run_cli(["build", "phase", "start", "1"], cwd=tree1, state_dir=sdir, check=True)
    (tree1 / "src" / "auth.py").write_text("def check(pw): return len(pw) >= 8\n", encoding="utf-8")
    git_run(["add", "src/auth.py"], cwd=tree1)
    git_run(["commit", "-m", "feat: auth"], cwd=tree1)
    sha = git_run(["rev-parse", "HEAD"], cwd=tree1)
    run_cli(["build", "phase", "report", "1", "--became", "Added auth", "--commit", sha, "--check", "scripts/check", "passed"], cwd=tree1, state_dir=sdir, check=True)
    run_cli(["build", "phase", "done", "1"], cwd=tree1, state_dir=sdir, check=True)
    run_cli(["review", "start"], cwd=tree1, state_dir=sdir, check=True)

    # Verify spec list & spec show inside tree1
    listed = json.loads(run_cli(["spec", "list", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
    assert any(i["id"] == "auth#login" for i in listed)
    shown = json.loads(run_cli(["spec", "show", "auth#login", "--json"], cwd=tree1, state_dir=sdir, check=True).stdout)
    assert shown["why"] == "Protect accounts." and len(shown["archive"]) == 1

print("ok")
PY
