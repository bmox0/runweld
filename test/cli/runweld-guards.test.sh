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
from v9_helpers import REPO_ROOT, git_run, init_factory, init_state_env, make_repo, onboard_repo, run_cli

# 1. Exact 16-branch tree (7 base + 9 stages) and zero removed/legacy v8 commands
parser = build_parser()
expected_l1 = {
    "help", "factory", "project", "next", "task", "admin", "ui",
    "grill", "prototype", "spec", "plan", "build", "review", "judge", "human-gate", "finish",
}
assert set(parser.subcommand_map.keys()) == expected_l1, set(parser.subcommand_map.keys())
assert "onboard" not in parser.subcommand_map
assert "project" not in parser.subcommand_map["admin"].subcommand_map["update"].subcommand_map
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
assert len(paths) > 70

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    sdir = init_state_env(tmp)
    for path in paths:
        h1 = run_cli(["help", *path], cwd=tmp, state_dir=sdir, check=True)
        h2 = run_cli([*path, "--help"], cwd=tmp, state_dir=sdir, check=True)
        assert h1.stdout == h2.stdout, f"help mismatch for {path}"
    bad = run_cli(["help", "unknown-cmd"], cwd=tmp, state_dir=sdir)
    assert bad.returncode == 2 and "unknown-help" in bad.stderr

    # 3. Guard holes, zero-footprint onboarding, factory knowledge, and 4 contract regressions
    repo = make_repo(tmp)
    # Unlinked repo refuses task start
    r = run_cli(["task", "start", "alpha", "--goal", "Test"], cwd=repo, state_dir=sdir)
    assert r.returncode != 0 and "not-onboarded" in r.stderr

    fdir = onboard_repo(repo, state_dir=sdir)
    # Write factory-hosted AGENTS.md, lesson, and local secrets template
    (fdir / "projects" / "project" / "AGENTS.md").write_text("# Factory Rules for Project\n", encoding="utf-8")
    run_cli(["project", "lesson", "add", "--text", "Keep imports stdlib-only", "--role", "implementer"], cwd=repo, state_dir=sdir, check=True)
    sec_info = json.loads(run_cli(["project", "secrets", "--init", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert Path(sec_info["path"]).is_file()

    info = json.loads(run_cli(["task", "start", "alpha", "--goal", "Guard tests", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    tree = Path(info["worktree"])
    tdir = Path(info["task_dir"])

    # External worktree & invisible AGENTS.md symlink under .git/info/exclude
    assert not tree.is_relative_to(repo), "worktree must live outside target repo"
    assert (tree / "AGENTS.md").is_symlink()
    assert git_run(["status", "--porcelain"], cwd=tree) == ""
    assert git_run(["status", "--porcelain"], cwd=repo) == ""

    # `runweld next --details` injects factory knowledge (AGENTS.md + lessons)
    nxt_det = run_cli(["next", "--details"], cwd=tree, state_dir=sdir, check=True)
    assert "Factory Rules for Project" in nxt_det.stdout
    assert "Keep imports stdlib-only" in nxt_det.stdout

    # Stage guards refuse out-of-stage calls
    for cmd in (
        ["spec", "start"], ["spec", "apply"], ["plan", "start"], ["build", "start"],
        ["build", "decision", "--question", "q", "--from", "s", "--answer", "a", "--why", "w", "--cost", "c"],
        ["human-gate", "note", "add", "--text", "hi", "--cause", "bug"],
        ["review", "start"], ["judge", "land", "backup"], ["finish", "apply"],
    ):
        res = run_cli(cmd, cwd=tree, state_dir=sdir)
        assert res.returncode != 0 and "wrong-stage" in res.stderr, f"expected wrong-stage for {cmd}: {res.stderr}"

    # Regression #1: grill done cannot wipe open questions; clearing preserves Q&A history
    run_cli(["grill", "start"], cwd=tree, state_dir=sdir, check=True)
    run_cli(["grill", "save", "--question", "Whose orders are visible?"], cwd=tree, state_dir=sdir, check=True)
    res = run_cli(["grill", "done", "--result", "Discussed"], cwd=tree, state_dir=sdir)
    assert res.returncode != 0 and "open-questions" in res.stderr
    saved_g = json.loads(run_cli(["grill", "save", "--clear-questions", "--result", "Own orders only", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
    assert saved_g["questions"] == [] and saved_g["qa"] == [{"question": "Whose orders are visible?", "answer": "Own orders only"}], saved_g
    run_cli(["grill", "done", "--result", "Own orders only"], cwd=tree, state_dir=sdir, check=True)

    # Regression #2: prototype done requires existing artifact
    run_cli(["prototype", "start"], cwd=tree, state_dir=sdir, check=True)
    res = run_cli(["prototype", "done", "--result", "Looks fine"], cwd=tree, state_dir=sdir)
    assert res.returncode != 0 and "missing-artifact" in res.stderr
    proto = tdir / "artifacts" / "v1.html"
    proto.write_text("<p>v1</p>\n", encoding="utf-8")
    run_cli(["prototype", "done", "--result", "Picked v1", "--artifact", str(proto)], cwd=tree, state_dir=sdir, check=True)

    # Spec stage -> Plan stage -> editable run.toml binding -> Build stage herdr handoff + territory & grant enforcement
    run_toml = tdir / "run.toml"
    assert run_toml.is_file(), "task start must create editable <task>/run.toml"
    run_cli(["spec", "approve", "--none", "--reason", "Internal", "--by", "Oleg", "--words", "ok"], cwd=tree, state_dir=sdir, check=True)
    run_cli(["plan", "start"], cwd=tree, state_dir=sdir, check=True)

    # Bundled workflow/plan/references/example.md compiles cleanly end-to-end
    example_plan = (REPO_ROOT / "workflow" / "plan" / "references" / "example.md").read_text(encoding="utf-8")
    (tdir / "plan.md").write_text(example_plan, encoding="utf-8")
    run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)

    # Plan cycle detection (P1 -> P2 -> P1) MUST fail with bad-plan and report the cycle chain
    (tdir / "plan.md").write_text(
        "# Cyclic\n\nGate: normal\n\n## Phases\n\n### Phase 1: One\nTerritory: src/a.py\nWaits: 2\n\n### Phase 2: Two\nTerritory: src/b.py\nWaits: 1\n\n## Done\n\n1. Works\n",
        encoding="utf-8",
    )
    cyc_res = run_cli(["plan", "compile"], cwd=tree, state_dir=sdir)
    assert cyc_res.returncode != 0 and "bad-plan" in cyc_res.stderr and "P1 -> P2 -> P1" in cyc_res.stderr, cyc_res.stderr

    # Transitive territory dependency + backticks around Territory paths MUST compile cleanly
    (tdir / "plan.md").write_text(
        "# Transitive\n\nGate: normal\n\n## Phases\n\n### Phase 1: First\nTerritory: `src/shared/`\nWaits: none\n\n### Phase 2: Mid\nTerritory: src/mid/\nWaits: 1\n\n### Phase 3: Last\nTerritory: `src/shared/`\nWaits: 2\n\n## Done\n\n1. Works\n",
        encoding="utf-8",
    )
    trans_out = json.loads(run_cli(["plan", "compile", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)
    assert trans_out["phases"] == 3

    (tdir / "plan.md").write_text(
        "# Guard tests\n\nGate: normal\n\n## Phases\n\n### Phase 1: App\nTerritory: src/app.py\nWaits: none\n\n### Phase 2: Extra\nTerritory: src/extra.py\nWaits: 1\n\n## Done\n\n1. Works\n",
        encoding="utf-8",
    )
    run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
    (tdir / "summary.md").write_text("Two sequential phases.\n", encoding="utf-8")
    rev1 = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)["revision"]
    # Editing run.toml after plan review MUST invalidate revision hash
    run_toml.write_text(run_toml.read_text(encoding="utf-8").replace('model = "gpt-5-mini"', 'model = "gpt-5-custom"'), encoding="utf-8")
    stale = run_cli(["plan", "approve", "--revision", rev1, "--by", "Oleg", "--words", "go"], cwd=tree, state_dir=sdir)
    assert stale.returncode != 0 and "review-stale" in stale.stderr
    # Live admin executor show reflects edited run.toml before approval
    ex_live = json.loads(run_cli(["admin", "executor", "show", "alpha", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert ex_live["executors"]["secondary"]["model"] == "gpt-5-custom"
    rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)["revision"]
    assert rev != rev1
    run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree, state_dir=sdir, check=True)
    # Post-approval edits to run.toml do NOT silently alter frozen executors and are flagged as drifted
    run_toml.write_text(run_toml.read_text(encoding="utf-8").replace('model = "gpt-5-custom"', 'model = "gpt-5-drifted"'), encoding="utf-8")
    ex_frozen = json.loads(run_cli(["admin", "executor", "show", "alpha", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert ex_frozen["executors"]["secondary"]["model"] == "gpt-5-custom" and ex_frozen["drifted"] is True

    # Herdr handoff enforcement, non-herdr override approval, overwrite protection & full build/review/judge coverage
    herdr_orch = {"HERDR_WORKSPACE_ID": "w1", "HERDR_PANE_ID": "w1:p1"}
    herdr_build = {"HERDR_WORKSPACE_ID": "w1", "HERDR_PANE_ID": "w1:p2"}
    nxt_herdr = json.loads(run_cli(["next", "--json"], cwd=tree, env=herdr_orch, state_dir=sdir, check=True).stdout)
    nxt_cmds = [a.get("command") or "" for a in nxt_herdr["actions"]]
    assert any("herdr tab create" in c for c in nxt_cmds)
    assert any("runweld task handoff" in c for c in nxt_cmds)
    assert any("herdr agent start" in c for c in nxt_cmds)
    assert any("herdr agent prompt" in c for c in nxt_cmds)

    res = run_cli(["build", "phase", "start", "1"], cwd=tree, env=herdr_orch, state_dir=sdir)
    assert res.returncode != 0 and "handoff-required" in res.stderr
    res = run_cli(["task", "handoff", "--kind", "local", "--note", "self-approved"], cwd=tree, env=herdr_orch, state_dir=sdir)
    assert res.returncode != 0 and "local-approval-required" in res.stderr
    for bypass_kind in ("native", "manual"):
        res = run_cli(["task", "handoff", "--kind", bypass_kind], cwd=tree, env=herdr_orch, state_dir=sdir)
        assert res.returncode != 0 and "herdr-override-approval-required" in res.stderr, res.stderr
        res = run_cli(["task", "handoff", "--kind", bypass_kind, "--by", "Oleg", "--words", "ok"], cwd=tree, env=herdr_orch, state_dir=sdir)
        assert res.returncode != 0 and "missing-override-note" in res.stderr, res.stderr
    res = run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p1"], cwd=tree, env=herdr_orch, state_dir=sdir)
    assert res.returncode != 0 and "same-herdr-pane" in res.stderr
    ho = json.loads(run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p2", "--json"], cwd=tree, env=herdr_orch, state_dir=sdir, check=True).stdout)
    assert Path(ho["brief"]).is_file() and "gpt-5-custom" in Path(ho["brief"]).read_text(encoding="utf-8")
    # Same workspace+pane metadata update (adding --agent) MUST succeed without --force
    ho2 = json.loads(run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p2", "--agent", "build-alpha", "--json"], cwd=tree, env=herdr_orch, state_dir=sdir, check=True).stdout)
    assert ho2["build_handoff"]["agent"] == "build-alpha"
    # Replacing handoff to another pane or different kind without --force MUST be refused
    res = run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p3"], cwd=tree, env=herdr_orch, state_dir=sdir)
    assert res.returncode != 0 and "handoff-exists" in res.stderr, res.stderr
    res = run_cli(["task", "handoff", "--kind", "local", "--by", "Oleg", "--words", "ok", "--note", "retry"], cwd=tree, env=herdr_orch, state_dir=sdir)
    assert res.returncode != 0 and "handoff-exists" in res.stderr, res.stderr
    # Replacing with --force MUST succeed (e.g., dead tab recovery)
    run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p3", "--force"], cwd=tree, env=herdr_orch, state_dir=sdir, check=True)
    run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p2", "--agent", "build-alpha", "--force"], cwd=tree, env=herdr_orch, state_dir=sdir, check=True)

    # Orchestrator pane MUST be blocked on build start/phase/grant/decision/review start
    for orch_cmd in (
        ["build", "start"],
        ["build", "phase", "start", "1"],
        ["build", "phase", "brief", "1"],
        ["build", "phase", "report", "1", "--became", "x", "--commit", "HEAD"],
        ["build", "phase", "done", "1"],
        ["build", "grant", "1", "README.md"],
        ["build", "decision", "--question", "q", "--from", "s", "--answer", "a", "--why", "w", "--cost", "low"],
        ["review", "start"],
    ):
        res = run_cli(orch_cmd, cwd=tree, env=herdr_orch, state_dir=sdir)
        assert res.returncode != 0 and "wrong-herdr-pane" in res.stderr, f"expected wrong-herdr-pane for {orch_cmd}: {res.stderr}"

    # Grant to waiting phase MUST be refused
    res = run_cli(["build", "grant", "1", "README.md"], cwd=tree, env=herdr_build, state_dir=sdir)
    assert res.returncode != 0 and "phase-not-active" in res.stderr

    # Territory violation on phase done MUST be refused until granted
    run_cli(["build", "phase", "start", "1"], cwd=tree, env=herdr_build, state_dir=sdir, check=True)
    (tree / "README.md").write_text("# Edited\n", encoding="utf-8")
    git_run(["add", "README.md"], cwd=tree)
    git_run(["commit", "-m", "touch outside"], cwd=tree)
    sha = git_run(["rev-parse", "HEAD"], cwd=tree)
    run_cli(["build", "phase", "report", "1", "--became", "Edited README", "--commit", sha, "--check", "scripts/check", "passed"], cwd=tree, state_dir=sdir, check=True)
    res = run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=sdir)
    assert res.returncode != 0 and "outside-territory" in res.stderr
    run_cli(["build", "grant", "1", "README.md"], cwd=tree, state_dir=sdir, check=True)
    run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=sdir, check=True)

    # Task cancel closes task permanently
    run_cli(["task", "cancel", "--by", "Oleg", "--reason", "Done testing"], cwd=tree, state_dir=sdir, check=True)
    res = run_cli(["build", "phase", "start", "2"], cwd=tree, state_dir=sdir)
    assert res.returncode != 0 and "task-closed" in res.stderr

    # `runweld next alpha` on cancelled task works in both text and --json modes
    nxt_cancel_txt = run_cli(["next", "alpha"], cwd=repo, state_dir=sdir, check=True)
    assert "alpha" in nxt_cancel_txt.stdout and "cancelled" in nxt_cancel_txt.stdout
    nxt_cancel_json = json.loads(run_cli(["next", "alpha", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert nxt_cancel_json["status"] == "cancelled"
    assert nxt_cancel_json["worktree"] and nxt_cancel_json["task_dir"] and nxt_cancel_json["branch"]
    assert nxt_cancel_json["actions"] == []

    # Spec drift detection & recovery
    beta = json.loads(run_cli(["task", "start", "beta", "--goal", "Spec drift tests", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    tree_b, tdir_b = Path(beta["worktree"]), Path(beta["task_dir"])
    run_cli(["grill", "skip", "--reason", "Testing spec drift"], cwd=tree_b, state_dir=sdir, check=True)
    run_cli(["prototype", "skip", "--reason", "Backend only"], cwd=tree_b, state_dir=sdir, check=True)
    run_cli(["spec", "start"], cwd=tree_b, state_dir=sdir, check=True)
    spec_v1 = (
        "# Alpha Rules\n\n## Why\nConsistent behavior.\n\n## Spec\n+ core#rule1\nAbout: Core rules\nMust return hi.\nWhy: Stable API.\nDone: greet() returns hi.\n"
    )
    (tdir_b / "spec.md").write_text(spec_v1, encoding="utf-8")
    run_cli(["spec", "check"], cwd=tree_b, state_dir=sdir, check=True)
    run_cli(["spec", "approve", "--by", "Oleg", "--words", "Approved v1"], cwd=tree_b, state_dir=sdir, check=True)

    run_cli(["plan", "start"], cwd=tree_b, state_dir=sdir, check=True)
    (tdir_b / "plan.md").write_text(
        "# Spec drift tests\n\nGate: small\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Works — you check\n",
        encoding="utf-8",
    )
    (tdir_b / "summary.md").write_text("Single phase.\n", encoding="utf-8")

    spec_v2 = (
        "# Alpha Rules\n\n## Why\nConsistent behavior.\n\n## Spec\n+ core#rule1\nAbout: Core rules\nMust return hello.\nWhy: Friendlier API.\nDone: greet() returns hello.\n"
    )
    (tdir_b / "spec.md").write_text(spec_v2, encoding="utf-8")
    for cmd in (
        ["plan", "compile"],
        ["plan", "review"],
        ["plan", "approve", "--revision", "deadbeef", "--by", "Oleg", "--words", "ok"],
    ):
        dr = run_cli(cmd, cwd=tree_b, state_dir=sdir)
        assert dr.returncode != 0 and "spec-drifted" in dr.stderr, f"expected spec-drifted for {cmd}: {dr.stderr}"

    run_cli(["spec", "check"], cwd=tree_b, state_dir=sdir, check=True)
    run_cli(["spec", "approve", "--by", "Oleg", "--words", "Approved v2"], cwd=tree_b, state_dir=sdir, check=True)
    run_cli(["plan", "compile"], cwd=tree_b, state_dir=sdir, check=True)
    rev_b = json.loads(run_cli(["plan", "review", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout)["revision"]
    run_cli(["plan", "approve", "--revision", rev_b, "--by", "Oleg", "--words", "Go"], cwd=tree_b, state_dir=sdir, check=True)

    run_cli(["build", "phase", "start", "1"], cwd=tree_b, state_dir=sdir, check=True)
    (tree_b / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    git_run(["add", "src/app.py"], cwd=tree_b)
    git_run(["commit", "-m", "feat: return hello"], cwd=tree_b)
    head_b = git_run(["rev-parse", "HEAD"], cwd=tree_b)
    run_cli(["build", "phase", "report", "1", "--became", "Updated greet", "--commit", head_b, "--check", "scripts/check", "passed"], cwd=tree_b, state_dir=sdir, check=True)
    run_cli(["build", "phase", "done", "1"], cwd=tree_b, state_dir=sdir, check=True)

    (tdir_b / "spec.md").write_text(spec_v2 + "\n<!-- drifted -->\n", encoding="utf-8")
    rs_drift = run_cli(["review", "start"], cwd=tree_b, state_dir=sdir)
    assert rs_drift.returncode != 0 and "spec-drifted" in rs_drift.stderr, rs_drift.stderr
    assert not (tree_b / "docs" / "spec").exists()
    assert git_run(["rev-parse", "HEAD"], cwd=tree_b) == head_b

    (tdir_b / "spec.md").write_text(spec_v2, encoding="utf-8")
    run_cli(["review", "start"], cwd=tree_b, state_dir=sdir, check=True)
    assert (tree_b / "docs" / "spec").is_dir()

    # Unapproved non-herdr handoff recorded outside Herdr MUST still be blocked inside Herdr
    run_cli(["task", "handoff", "--kind", "native"], cwd=tree_b, state_dir=sdir, check=True)
    for blocked_cmd in (
        ["review", "brief"],
        ["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0"],
        ["judge", "brief"],
    ):
        r_un = run_cli(blocked_cmd, cwd=tree_b, env=herdr_orch, state_dir=sdir)
        assert r_un.returncode != 0 and "handoff-override-unapproved" in r_un.stderr, f"expected handoff-override-unapproved for {blocked_cmd}: {r_un.stderr}"

    # Replacing with a real herdr handoff enforces pane ownership across review & judge, and routes orchestrator `next` to wait
    run_cli(["task", "handoff", "--kind", "herdr", "--workspace", "w1", "--pane", "w1:p2", "--agent", "build-beta", "--force"], cwd=tree_b, env=herdr_orch, state_dir=sdir, check=True)
    for blocked_cmd in (
        ["review", "brief"],
        ["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0"],
        ["review", "verify", "brief"],
        ["judge", "brief"],
    ):
        r_wp = run_cli(blocked_cmd, cwd=tree_b, env=herdr_orch, state_dir=sdir)
        assert r_wp.returncode != 0 and "wrong-herdr-pane" in r_wp.stderr, f"expected wrong-herdr-pane for {blocked_cmd}: {r_wp.stderr}"
    nxt_rev_orch = json.loads(run_cli(["next", "--json"], cwd=tree_b, env=herdr_orch, state_dir=sdir, check=True).stdout)
    assert len(nxt_rev_orch["actions"]) == 1 and nxt_rev_orch["actions"][0]["kind"] == "wait"

    (tdir_b / "spec.md").write_text(spec_v2 + "\n<!-- drifted in review -->\n", encoding="utf-8")
    sa_drift = run_cli(["spec", "apply"], cwd=tree_b, state_dir=sdir)
    assert sa_drift.returncode != 0 and "spec-drifted" in sa_drift.stderr, sa_drift.stderr

    # Global `runweld next` & `runweld task list` work from outside any git repo
    g_next = json.loads(run_cli(["next", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
    assert g_next["scope"] == "global" and any(t["id"] == "beta" for t in g_next["tasks"])
    g_list = json.loads(run_cli(["task", "list", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
    assert any(t["id"] == "beta" and t["project"] == "work/project" for t in g_list)

print("ok")
PY
