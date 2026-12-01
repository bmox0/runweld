#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path("src").resolve()))
sys.path.insert(0, str(Path("test/cli").resolve()))
from runweld.cli.parser import build_parser
from v8_helpers import REPO_ROOT, git_run, make_repo, onboard_repo, run_cli

# 1. Exact 15-branch tree (6 base + 9 stages) and zero removed/legacy commands
parser = build_parser()
expected_l1 = {
    "help", "onboard", "next", "task", "admin", "ui",
    "grill", "prototype", "spec", "plan", "build", "review", "judge", "human-gate", "finish",
}
assert set(parser.subcommand_map.keys()) == expected_l1
assert "skip" not in parser.subcommand_map["plan"].subcommand_map
assert "skip" not in parser.subcommand_map["grill"].subcommand_map["bug"].subcommand_map
assert "new" not in parser.subcommand_map["admin"].subcommand_map["run"].subcommand_map

# 2. 100% help parity across every single node in the tree
paths = []
def walk(node, prefix):
    for name, child in sorted(node.subcommand_map.items()):
        cur = [*prefix, name]
        paths.append(cur)
        walk(child, cur)
walk(parser, [])
assert len(paths) > 60

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    for path in paths:
        h1 = run_cli(["help", *path], cwd=tmp, check=True)
        h2 = run_cli([*path, "--help"], cwd=tmp, check=True)
        assert h1.stdout == h2.stdout, f"help mismatch for {path}"
    bad = run_cli(["help", "unknown-cmd"], cwd=tmp)
    assert bad.returncode == 2 and "unknown-help" in bad.stderr

    # 3. Guard holes & 4 contract regressions blocked
    repo = make_repo(tmp)
    # Hole #1: un-onboarded repo refuses task start even without .runweld/config.toml
    r = run_cli(["task", "start", "alpha", "--goal", "Test"], cwd=repo)
    assert r.returncode != 0 and "not-onboarded" in r.stderr

    onboard_repo(repo)
    info = json.loads(run_cli(["task", "start", "alpha", "--goal", "Guard tests", "--json"], cwd=repo, check=True).stdout)
    tree = Path(info["worktree"])
    tdir = Path(info["task_dir"])

    # Stage guards refuse out-of-stage calls
    for cmd in (
        ["spec", "start"], ["spec", "apply"], ["plan", "start"], ["build", "start"],
        ["build", "decision", "--question", "q", "--from", "s", "--answer", "a", "--why", "w", "--cost", "c"],
        ["human-gate", "note", "add", "--text", "hi", "--cause", "bug"],
        ["review", "start"], ["judge", "land", "backup"], ["finish", "apply"],
    ):
        res = run_cli(cmd, cwd=tree)
        assert res.returncode != 0 and "wrong-stage" in res.stderr, f"expected wrong-stage for {cmd}: {res.stderr}"

    # Regression #1: grill done cannot wipe open questions
    run_cli(["grill", "start"], cwd=tree, check=True)
    run_cli(["grill", "save", "--question", "Whose orders are visible?"], cwd=tree, check=True)
    res = run_cli(["grill", "done", "--result", "Discussed"], cwd=tree)
    assert res.returncode != 0 and "open-questions" in res.stderr
    run_cli(["grill", "save", "--clear-questions", "--result", "Own orders only"], cwd=tree, check=True)
    run_cli(["grill", "done", "--result", "Own orders only"], cwd=tree, check=True)

    # Regression #2: prototype done requires existing artifact
    run_cli(["prototype", "start"], cwd=tree, check=True)
    res = run_cli(["prototype", "done", "--result", "Looks fine"], cwd=tree)
    assert res.returncode != 0 and "missing-artifact" in res.stderr
    proto = tdir / "artifacts" / "v1.html"
    proto.write_text("<p>v1</p>\n", encoding="utf-8")
    run_cli(["prototype", "done", "--result", "Picked v1", "--artifact", str(proto)], cwd=tree, check=True)

    # Spec stage -> Plan stage -> editable run.toml binding -> Build stage herdr handoff + territory & grant enforcement
    run_toml = tdir / "run.toml"
    assert run_toml.is_file(), "task start must create editable <task>/run.toml"
    run_cli(["spec", "approve", "--none", "--reason", "Internal", "--by", "Oleg", "--words", "ok"], cwd=tree, check=True)
    run_cli(["plan", "start"], cwd=tree, check=True)

    # Bundled workflow/plan/references/example.md compiles cleanly end-to-end
    example_plan = (REPO_ROOT / "workflow" / "plan" / "references" / "example.md").read_text(encoding="utf-8")
    (tdir / "plan.md").write_text(example_plan, encoding="utf-8")
    run_cli(["plan", "compile"], cwd=tree, check=True)

    # Plan cycle detection (P1 -> P2 -> P1) MUST fail with bad-plan and report the cycle chain
    (tdir / "plan.md").write_text(
        "# Cyclic\n\nGate: normal\n\n## Phases\n\n### Phase 1: One\nTerritory: src/a.py\nWaits: 2\n\n### Phase 2: Two\nTerritory: src/b.py\nWaits: 1\n\n## Done\n\n1. Works\n",
        encoding="utf-8",
    )
    cyc_res = run_cli(["plan", "compile"], cwd=tree)
    assert cyc_res.returncode != 0 and "bad-plan" in cyc_res.stderr and "P1 -> P2 -> P1" in cyc_res.stderr, cyc_res.stderr

    # Transitive territory dependency + backticks around Territory paths MUST compile cleanly
    (tdir / "plan.md").write_text(
        "# Transitive\n\nGate: normal\n\n## Phases\n\n### Phase 1: First\nTerritory: `src/shared/`\nWaits: none\n\n### Phase 2: Mid\nTerritory: src/mid/\nWaits: 1\n\n### Phase 3: Last\nTerritory: `src/shared/`\nWaits: 2\n\n## Done\n\n1. Works\n",
        encoding="utf-8",
    )
    trans_out = json.loads(run_cli(["plan", "compile", "--json"], cwd=tree, check=True).stdout)
    assert trans_out["phases"] == 3

    (tdir / "plan.md").write_text(
        "# Guard tests\n\nGate: normal\n\n## Phases\n\n### Phase 1: App\nTerritory: src/app.py\nWaits: none\n\n### Phase 2: Extra\nTerritory: src/extra.py\nWaits: 1\n\n## Done\n\n1. Works\n",
        encoding="utf-8",
    )
    run_cli(["plan", "compile"], cwd=tree, check=True)
    (tdir / "summary.md").write_text("Two sequential phases.\n", encoding="utf-8")
    rev1 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, check=True).stdout)["revision"]
    # Editing run.toml after plan review MUST invalidate revision hash
    run_toml.write_text(run_toml.read_text(encoding="utf-8").replace('model = "gpt-5-mini"', 'model = "gpt-5-custom"'), encoding="utf-8")
    stale = run_cli(["plan", "approve", "--revision", rev1, "--by", "Oleg", "--words", "go"], cwd=tree)
    assert stale.returncode != 0 and "review-stale" in stale.stderr
    # Live admin executor show reflects edited run.toml before approval
    ex_live = json.loads(run_cli(["admin", "executor", "show", "alpha", "--json"], cwd=repo, check=True).stdout)
    assert ex_live["executors"]["secondary"]["model"] == "gpt-5-custom"
    rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, check=True).stdout)["revision"]
    assert rev != rev1
    run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree, check=True)
    # Post-approval edits to run.toml do NOT silently alter frozen executors and are flagged as drifted
    run_toml.write_text(run_toml.read_text(encoding="utf-8").replace('model = "gpt-5-custom"', 'model = "gpt-5-drifted"'), encoding="utf-8")
    ex_frozen = json.loads(run_cli(["admin", "executor", "show", "alpha", "--json"], cwd=repo, check=True).stdout)
    assert ex_frozen["executors"]["secondary"]["model"] == "gpt-5-custom" and ex_frozen["drifted"] is True

    # Herdr handoff enforcement: inside a herdr workspace, build phase start MUST refuse until handoff is recorded
    herdr_orch = {"HERDR_WORKSPACE_ID": "w1", "HERDR_PANE_ID": "w1:p1"}
    herdr_build = {"HERDR_WORKSPACE_ID": "w1", "HERDR_PANE_ID": "w1:p2"}
    res = run_cli(["build", "phase", "start", "1"], cwd=tree, env=herdr_orch)
    assert res.returncode != 0 and "handoff-required" in res.stderr
    # Recording handoff to the same orchestrator pane MUST be refused
    res = run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p1"], cwd=tree, env=herdr_orch)
    assert res.returncode != 0 and "same-herdr-pane" in res.stderr
    # Recording handoff to a fresh build pane writes build-handoff.md
    ho = json.loads(run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p2", "--agent", "codex", "--json"], cwd=tree, env=herdr_orch, check=True).stdout)
    assert Path(ho["brief"]).is_file() and "gpt-5-custom" in Path(ho["brief"]).read_text(encoding="utf-8")
    # Orchestrator pane STILL cannot start build phases (`wrong-herdr-pane`)
    res = run_cli(["build", "phase", "start", "1"], cwd=tree, env=herdr_orch)
    assert res.returncode != 0 and "wrong-herdr-pane" in res.stderr

    # Grant to waiting phase MUST be refused (closes 7.3 Hole #9)
    res = run_cli(["build", "grant", "1", "README.md"], cwd=tree, env=herdr_build)
    assert res.returncode != 0 and "phase-not-active" in res.stderr

    # Territory violation on phase done MUST be refused until granted (and build phase start succeeds in herdr_build pane!)
    run_cli(["build", "phase", "start", "1"], cwd=tree, env=herdr_build, check=True)
    (tree / "README.md").write_text("# Edited\n", encoding="utf-8")
    git_run(["add", "README.md"], cwd=tree)
    git_run(["commit", "-m", "touch outside"], cwd=tree)
    sha = git_run(["rev-parse", "HEAD"], cwd=tree)
    run_cli(["build", "phase", "report", "1", "--became", "Edited README", "--commit", sha, "--check", "scripts/check", "passed"], cwd=tree, check=True)
    res = run_cli(["build", "phase", "done", "1"], cwd=tree)
    assert res.returncode != 0 and "outside-territory" in res.stderr
    run_cli(["build", "grant", "1", "README.md"], cwd=tree, check=True)
    run_cli(["build", "phase", "done", "1"], cwd=tree, check=True)

    # Task cancel closes task permanently
    run_cli(["task", "cancel", "--by", "Oleg", "--reason", "Done testing"], cwd=tree, check=True)
    res = run_cli(["build", "phase", "start", "2"], cwd=tree)
    assert res.returncode != 0 and "task-closed" in res.stderr

    # `runweld next alpha` on cancelled task works in both text and --json modes
    nxt_cancel_txt = run_cli(["next", "alpha"], cwd=repo, check=True)
    assert "alpha" in nxt_cancel_txt.stdout and "cancelled" in nxt_cancel_txt.stdout
    nxt_cancel_json = json.loads(run_cli(["next", "alpha", "--json"], cwd=repo, check=True).stdout)
    assert nxt_cancel_json["status"] == "cancelled"
    assert nxt_cancel_json["worktree"] and nxt_cancel_json["task_dir"] and nxt_cancel_json["branch"]
    assert nxt_cancel_json["actions"] == []

    # Spec drift detection & recovery across plan, build -> review start, and review -> spec apply
    beta = json.loads(run_cli(["task", "start", "beta", "--goal", "Spec drift tests", "--json"], cwd=repo, check=True).stdout)
    tree_b, tdir_b = Path(beta["worktree"]), Path(beta["task_dir"])
    run_cli(["grill", "skip", "--reason", "Testing spec drift"], cwd=tree_b, check=True)
    run_cli(["prototype", "skip", "--reason", "Backend only"], cwd=tree_b, check=True)
    run_cli(["spec", "start"], cwd=tree_b, check=True)
    spec_v1 = (
        "# Alpha Rules\n\n## Why\nConsistent behavior.\n\n## Spec\n+ core#rule1\nAbout: Core rules\nMust return hi.\nWhy: Stable API.\nDone: greet() returns hi.\n"
    )
    (tdir_b / "spec.md").write_text(spec_v1, encoding="utf-8")
    run_cli(["spec", "check"], cwd=tree_b, check=True)
    run_cli(["spec", "approve", "--by", "Oleg", "--words", "Approved v1"], cwd=tree_b, check=True)

    run_cli(["plan", "start"], cwd=tree_b, check=True)
    (tdir_b / "plan.md").write_text(
        "# Spec drift tests\n\nGate: small\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Works — you check\n",
        encoding="utf-8",
    )
    (tdir_b / "summary.md").write_text("Single phase.\n", encoding="utf-8")

    # Modify spec.md after spec approve -> plan compile, plan review, plan approve MUST fail with spec-drifted
    spec_v2 = (
        "# Alpha Rules\n\n## Why\nConsistent behavior.\n\n## Spec\n+ core#rule1\nAbout: Core rules\nMust return hello.\nWhy: Friendlier API.\nDone: greet() returns hello.\n"
    )
    (tdir_b / "spec.md").write_text(spec_v2, encoding="utf-8")
    for cmd in (
        ["plan", "compile"],
        ["plan", "review"],
        ["plan", "approve", "--revision", "deadbeef", "--by", "Oleg", "--words", "ok"],
    ):
        dr = run_cli(cmd, cwd=tree_b)
        assert dr.returncode != 0 and "spec-drifted" in dr.stderr, f"expected spec-drifted for {cmd}: {dr.stderr}"

    # Re-approving spec.md in plan stage (spec check + spec approve) unlocks plan compile/review/approve
    run_cli(["spec", "check"], cwd=tree_b, check=True)
    run_cli(["spec", "approve", "--by", "Oleg", "--words", "Approved v2"], cwd=tree_b, check=True)
    run_cli(["plan", "compile"], cwd=tree_b, check=True)
    rev_b = json.loads(run_cli(["plan", "review", "--json"], cwd=tree_b, check=True).stdout)["revision"]
    run_cli(["plan", "approve", "--revision", rev_b, "--by", "Oleg", "--words", "Go"], cwd=tree_b, check=True)

    # Complete phase 1 in build stage
    run_cli(["build", "phase", "start", "1"], cwd=tree_b, check=True)
    (tree_b / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    git_run(["add", "src/app.py"], cwd=tree_b)
    git_run(["commit", "-m", "feat: return hello"], cwd=tree_b)
    head_b = git_run(["rev-parse", "HEAD"], cwd=tree_b)
    run_cli(["build", "phase", "report", "1", "--became", "Updated greet", "--commit", head_b, "--check", "scripts/check", "passed"], cwd=tree_b, check=True)
    run_cli(["build", "phase", "done", "1"], cwd=tree_b, check=True)

    # Modify spec.md during build -> review start MUST fail with spec-drifted and MUST NOT commit to docs/spec/
    (tdir_b / "spec.md").write_text(spec_v2 + "\n<!-- drifted -->\n", encoding="utf-8")
    rs_drift = run_cli(["review", "start"], cwd=tree_b)
    assert rs_drift.returncode != 0 and "spec-drifted" in rs_drift.stderr, rs_drift.stderr
    assert not (tree_b / "docs" / "spec").exists()
    assert git_run(["rev-parse", "HEAD"], cwd=tree_b) == head_b

    # Restoring approved spec.md lets review start succeed
    (tdir_b / "spec.md").write_text(spec_v2, encoding="utf-8")
    run_cli(["review", "start"], cwd=tree_b, check=True)
    assert (tree_b / "docs" / "spec").is_dir()

    # Modifying spec.md during review -> spec apply MUST refuse with spec-drifted
    (tdir_b / "spec.md").write_text(spec_v2 + "\n<!-- drifted in review -->\n", encoding="utf-8")
    sa_drift = run_cli(["spec", "apply"], cwd=tree_b)
    assert sa_drift.returncode != 0 and "spec-drifted" in sa_drift.stderr, sa_drift.stderr

print("ok")
PY
