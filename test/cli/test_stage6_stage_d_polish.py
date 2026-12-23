"""Stage 6 (Stage D) polish tests: profiles, human gates, max_auto_rounds cap, owner comments, report.md."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import stat
import tempfile
import unittest

from runweld.engine.report import render_task_report
from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import (
    factory_max_auto_rounds,
    read_factory_config,
    write_factory_config,
)
from runweld.state import db
from runweld.state.schema import NAMED_AGENT_ROLES, resolve_role_executor
from runweld.state.store import load_state, resolve_task_ref
from runweld.ui.snapshot import build_global_snapshot
from cli_helpers import (
    HELPERS_DIR,
    complete_clarify,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


def write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


async def _run_stage6_stage_d_polish() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td).resolve()
        sdir = init_state_env(tmp)
        repo = make_repo(tmp)
        onboard_repo(repo, state_dir=sdir)
        fref = db.get_factory("work")
        assert fref is not None

        bins = tmp / "bins"
        bins.mkdir()

        # ------------------------------------------------------------------
        # 1. Executor profile catalog (add / list / use) + prototyper role
        # ------------------------------------------------------------------
        assert "prototyper" in NAMED_AGENT_ROLES

        # Add Codex and Gemini presets
        added_codex = json.loads(
            run_cli(
                [
                    "profile", "add", "codex", "--factory", "work",
                    "--primary", "gpt-6.2-astra", "--primary-provider", "codex", "--primary-effort", "high",
                    "--secondary", "gpt-6.2-sol", "--secondary-provider", "codex", "--secondary-effort", "high",
                    "--json",
                ],
                cwd=repo, state_dir=sdir, check=True,
            ).stdout
        )
        assert added_codex["profile"] == "codex" and added_codex["tiers"]["secondary"]["effort"] == "high"

        run_cli(
            [
                "profile", "add", "agy", "--factory", "work",
                "--primary", "gemini-3.8-pro", "--primary-provider", "agy",
                "--secondary", "gemini-3.8-flash", "--secondary-provider", "agy",
                "--json",
            ],
            cwd=repo, state_dir=sdir, check=True,
        )

        listed = json.loads(run_cli(["profile", "list", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert set(listed["profiles"].keys()) == {"fixture", "codex", "agy"}, listed
        assert listed["profiles"]["codex"] == added_codex["tiers"], listed

        # Switch project to `agy`, verify project.toml updated, then create a task with explicit `--profile codex`
        run_cli(["profile", "use", "agy", "--project", "--json"], cwd=repo, state_dir=sdir, check=True)
        t_codex = json.loads(
            run_cli(["task", "start", "prof-task", "--goal", "Test profile & gates", "--profile", "codex", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
        )
        tree_c, tdir_c = Path(t_codex["worktree"]), Path(t_codex["task_dir"])
        ex_show = json.loads(run_cli(["task", "executors", "prof-task", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert ex_show.get("profile") == "codex", ex_show
        assert ex_show["tiers"]["secondary"]["provider"] == "codex"
        assert ex_show["roles"]["planner"]["model"] == "gpt-6.2-astra"
        assert resolve_role_executor(ex_show, "prototyper")["model"] == "gpt-6.2-sol"

        # Switch task profile via `profile use agy prof-task`
        run_cli(["profile", "use", "agy", "prof-task", "--json"], cwd=repo, state_dir=sdir, check=True)
        ex_after = json.loads(run_cli(["task", "executors", "prof-task", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert ex_after.get("profile") == "agy" and ex_after["tiers"]["secondary"]["model"] == "gemini-3.8-flash", ex_after

        # UI snapshot exposes factory profiles, project profile, and task prototyper role!
        snap, _etag = build_global_snapshot()
        fac_snap = next(f for f in snap["factories"] if f["name"] == "work")
        assert set((fac_snap.get("profiles") or {}).keys()) == {"fixture", "codex", "agy"}, fac_snap
        assert "default_profile" not in fac_snap
        assert fac_snap["pipeline"]["max_auto_rounds"] == 1
        proj_snap = snap["projects"][0]
        assert proj_snap.get("profile") == "agy", proj_snap
        task_snap = proj_snap["tasks"][0]
        assert task_snap.get("profile") == "agy" and "prototyper" in (task_snap.get("roles") or {}), task_snap

        # ------------------------------------------------------------------
        # 2. Mandatory --by / --words on clarify done, clarify bug done, prototype done
        # ------------------------------------------------------------------
        run_cli(["clarify", "start", "prof-task"], cwd=tree_c, state_dir=sdir, check=True)
        bad_gd = run_cli(["clarify", "done", "prof-task", "--result", "clear"], cwd=tree_c, state_dir=sdir)
        assert bad_gd.returncode != 0 and "--by" in bad_gd.stderr and "--words" in bad_gd.stderr, bad_gd.stderr
        ok_gd = json.loads(
            run_cli(["clarify", "done", "prof-task", "--result", "clear", "--by", "Oleg", "--words", "clarify ok", "--json"], cwd=tree_c, state_dir=sdir, check=True).stdout
        )
        assert ok_gd["clarify"]["approved_by"] == "Oleg" and ok_gd["clarify"]["approved_words"] == "clarify ok"

        # Native-agent prototype flow: prototype start + prototype save (one-shot Q&A + artifact + result),
        # and prototype done enforces existing --artifact AND mandatory --by/--words
        run_cli(["prototype", "start", "prof-task", "--json"], cwd=tree_c, state_dir=sdir, check=True)
        bad_pd_noart = run_cli(
            ["prototype", "done", "prof-task", "--result", "v1", "--by", "Oleg", "--words", "proto ok"],
            cwd=tree_c, state_dir=sdir,
        )
        assert bad_pd_noart.returncode != 0 and "missing-artifact" in bad_pd_noart.stderr, bad_pd_noart.stderr
        bad_pd_missing = run_cli(
            [
                "prototype", "done", "prof-task",
                "--result", "v1",
                "--artifact", str(tdir_c / "artifacts" / "does-not-exist.html"),
                "--by", "Oleg", "--words", "proto ok",
            ],
            cwd=tree_c, state_dir=sdir,
        )
        assert bad_pd_missing.returncode != 0 and "missing-artifact" in bad_pd_missing.stderr, bad_pd_missing.stderr

        proto_art = tdir_c / "artifacts" / "v1.html"
        proto_art.parent.mkdir(parents=True, exist_ok=True)
        proto_art.write_text("<h1>v1</h1>\n", encoding="utf-8")
        saved_proto = json.loads(
            run_cli(
                [
                    "prototype", "save", "prof-task",
                    "--question", "Prefer sidebar or inline filter chips?",
                    "--answer", "Inline filter chips",
                    "--artifact", str(proto_art),
                    "--result", "v1 inline filter chips",
                    "--json",
                ],
                cwd=tree_c, state_dir=sdir, check=True,
            ).stdout
        )
        assert saved_proto["questions"] == [], saved_proto
        assert saved_proto["qa"] == [
            {"question": "Prefer sidebar or inline filter chips?", "answer": "Inline filter chips"}
        ], saved_proto
        assert Path(saved_proto["artifact"]).resolve() == proto_art.resolve(), saved_proto
        assert saved_proto["result"] == "v1 inline filter chips", saved_proto

        bad_pd = run_cli(["prototype", "done", "prof-task", "--result", "v1", "--artifact", str(proto_art)], cwd=tree_c, state_dir=sdir)
        assert bad_pd.returncode != 0 and "--by" in bad_pd.stderr and "--words" in bad_pd.stderr, bad_pd.stderr
        ok_pd = json.loads(
            run_cli(["prototype", "done", "prof-task", "--result", "v1", "--artifact", str(proto_art), "--by", "Oleg", "--words", "proto ok", "--json"], cwd=tree_c, state_dir=sdir, check=True).stdout
        )
        assert ok_pd["prototype"]["approved_by"] == "Oleg" and ok_pd["prototype"]["approved_words"] == "proto ok"

        # Bug task: clarify bug done MUST require --by and --words
        t_bug = json.loads(run_cli(["task", "start", "bug-gate", "--goal", "Fix crash", "--bug", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        tree_b, tdir_b = Path(t_bug["worktree"]), Path(t_bug["task_dir"])
        run_cli(["clarify", "bug", "start", "bug-gate"], cwd=tree_b, state_dir=sdir, check=True)
        red = tdir_b / "artifacts" / "repro.log"
        red.parent.mkdir(parents=True, exist_ok=True)
        red.write_text("FAIL\n", encoding="utf-8")
        bad_bd = run_cli(["clarify", "bug", "done", "bug-gate", "--result", "repro", "--command", "scripts/test", "--artifact", str(red)], cwd=tree_b, state_dir=sdir)
        assert bad_bd.returncode != 0 and "--by" in bad_bd.stderr and "--words" in bad_bd.stderr, bad_bd.stderr
        ok_bd = json.loads(
            run_cli(["clarify", "bug", "done", "bug-gate", "--result", "repro", "--command", "scripts/test", "--artifact", str(red), "--by", "Oleg", "--words", "bug ok", "--json"], cwd=tree_b, state_dir=sdir, check=True).stdout
        )
        assert ok_bd["bug"]["approved_by"] == "Oleg" and ok_bd["bug"]["approved_words"] == "bug ok"

        # ------------------------------------------------------------------
        # 3. max_auto_rounds cap (default=1 -> pause before round 2 -> resume grants +1)
        #    AND deferred verifier (runs ONLY after reviewer is clean!)
        # ------------------------------------------------------------------
        # Configure factory max_auto_rounds = 1 and switch project back to codex
        fcfg = read_factory_config(fref)
        assert factory_max_auto_rounds(fref) == 1
        fcfg["pipeline"] = {"max_auto_rounds": 1}
        write_factory_config(fref, fcfg)
        run_cli(["profile", "use", "codex", "--project", "--json"], cwd=repo, state_dir=sdir, check=True)

        t_cap = json.loads(run_cli(["task", "start", "cap-demo", "--goal", "Test auto round cap", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        tree_k, tdir_k = Path(t_cap["worktree"]), Path(t_cap["task_dir"])
        complete_clarify(result="Implement the feature exercised by Judge rounds.", cwd=tree_k, state_dir=sdir)
        run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip"], cwd=tree_k, state_dir=sdir, check=True)
        run_cli(["plan", "start"], cwd=tree_k, state_dir=sdir, check=True)
        (tdir_k / "plan.md").write_text(
            "# Cap Demo\n\n## Phases\n\n### Phase 1: Feature\nTerritory: src/cap.py\nWaits: none\n\n## Done\n\n1. Feature works\n",
            encoding="utf-8",
        )
        (tdir_k / "summary.md").write_text("One phase.\n", encoding="utf-8")
        write_run_contract(tdir_k, phase_checks={1: ["test -f src/cap.py"]}, verification={1: {
            "setup": "Use the latest src/cap.py in the worktree",
            "action": "Import src.cap",
            "interactions": ["Read the exported value V"],
            "expected": "V is a positive integer and matches this revision",
            "cleanup": "Use Python -B to leave no import cache",
            "needs": [], "mocks": [],
        }})
        run_cli(["plan", "compile"], cwd=tree_k, state_dir=sdir, check=True)
        satisfy_baseline(cwd=tree_k, state_dir=sdir)
        rev_k = json.loads(run_cli(["plan", "review", "--json"], cwd=tree_k, state_dir=sdir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "--revision", rev_k, "--by", "Oleg", "--words", "plan ok"], cwd=tree_k, state_dir=sdir, check=True)

        # The Judge requests three rounds, then passes after the second explicit grant.
        cap_codex = write_exec(
            bins / "cap-codex",
            f"import sys\nsys.path.insert(0, {str(HELPERS_DIR)!r})\n" + r'''
from cli_helpers import verification_steps
import tomllib
import json, os, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
args = sys.argv[1:]
last_file = Path(args[args.index("-o") + 1])
resuming = args[:4] == ["-a", "never", "exec", "resume"]
if resuming:
    settings = [value for flag, value in zip(args, args[1:]) if flag == "-c" and value.startswith("sandbox_mode=")]
    assert len(settings) == 1 and "-s" not in args, args
    sandbox = json.loads(settings[0].split("=", 1)[1])
else:
    sandbox = args[args.index("-s") + 1]
tdir = Path(os.environ["RUNWELD_TASK_PATH"])

def commit_file(rel, content, msg):
    p = Path.cwd() / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.com", "commit", "-m", msg, "--", rel],
        check=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

if "Implementer Brief" in prompt:
    assert sandbox == "danger-full-access", f"implementer must run with danger-full-access, got {sandbox!r}"
    sha = commit_file("src/cap.py", "V = 1\n", "feat: cap v1")
    payload = {"status": "done", "became": "Created src/cap.py", "commits": [sha], "checks": {"test -f src/cap.py": "passed"}}
elif "# Round " in prompt and "Brief" in prompt:
    assert sandbox == "danger-full-access", f"round implementer must run with danger-full-access, got {sandbox!r}"
    n_file = tdir / ".round-counter"
    n = int(n_file.read_text()) + 1 if n_file.is_file() else 1
    assert resuming == (n > 1), args
    if resuming:
        assert args[args.index("--") + 1:] == ["t-cap", "-"], args
    n_file.write_text(str(n))
    (tdir / f".round-{n}-prompt").write_text(prompt, encoding="utf-8")
    sha = commit_file("src/cap.py", f"V = {n + 1}\n", f"fix: round {n}")
    payload = {"status": "done", "became": f"Applied round {n}", "commits": [sha], "note_sources": {str(n): "P1"}}
elif "Reviewer Brief" in prompt:
    assert not resuming, args
    assert sandbox == "workspace-write", f"reviewer runs with workspace-write, got {sandbox!r}"
    import re as _re
    cov = [{"req": r, "status": "verified", "evidence": "Checked in fixture"} for r in _re.findall(r"^- `((?:done|spec):[^`]+)`", prompt, _re.M)]
    payload = {"summary": "Clean review", "findings": [], "coverage": cov}
elif "Verify Brief" in prompt:
    assert sandbox == "danger-full-access", f"verifier must be danger-full-access, got {sandbox!r}"
    version = subprocess.check_output([sys.executable, "-B", "-c", "from src.cap import V; assert V > 0; print(V)"], text=True).strip()
    shot = tdir / "artifacts" / f"case-1-v{version}.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nok")
    run = tomllib.loads((tdir / "run.toml").read_text())
    steps = verification_steps(tdir, 1, run=run, capture=shot, detail=f"Read V={version}")
    payload = {"summary": "Verified", "results": [{"case": 1, "outcome": "passed", "steps": steps, "width": 1200}]}
elif "Judge Brief" in prompt:
    assert not resuming, args
    assert sandbox == "workspace-write", f"judge runs with workspace-write, got {sandbox!r}"
    j_file = tdir / ".judge-counter"
    j = int(j_file.read_text()) + 1 if j_file.is_file() else 1
    j_file.write_text(str(j))
    if j <= 3:
        payload = {
            "verdict": "round",
            "report": f"Judge wants round #{j}",
            "predicted": "round",
            "decisions": [],
            "notes": [{"text": f"Fix polish item {j}", "cause": "bug"}]
                     + ([{"text": "Preserve the interface", "cause": "off-plan"}] if j == 2 else []),
            "question": None,
        }
    else:
        payload = {
            "verdict": "pass",
            "report": "All clean after round 3.",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [{"behavior": "Applied planned feature and polish fixes", "plan_ref": "Phase 1"}],
        }
elif "Land Brief" in prompt:
    assert sandbox == "danger-full-access", f"lander must be danger-full-access, got {sandbox!r}"
    payload = {"guide": "# Guide\n\nLooks good.\n", "merge_message": None,
               "commits_shaped": False, "history_note": "Retained the feature and separate round fixes."}
else:
    raise RuntimeError(f"Unexpected prompt: {prompt[:120]}")

reply = "```json\n" + json.dumps(payload) + "\n```"
print(json.dumps({"type": "thread.started", "thread_id": "t-cap"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 15}}), flush=True)
last_file.write_text(reply, encoding="utf-8")
''',
        )
        tref_k = resolve_task_ref(cwd=tree_k, task_id="cap-demo")
        orch_cap = TaskOrchestrator(binary_overrides={"codex": str(cap_codex)})

        # First drive: runs cycle 1 -> judge round #1 (auto-allowed, 0 < 1) -> round-1 -> cycle 2 -> judge round #2 -> PAUSES at waiting_human!
        r1 = await orch_cap.drive_task(tref_k)
        assert r1["ok"] and r1["outcome"] == "waiting_human" and r1["stage"] == "judge", r1
        st_paused = load_state(tref_k)
        assert st_paused["build_blocker"] and st_paused["build_blocker"]["reason"] == "max_auto_rounds", st_paused["build_blocker"]
        assert st_paused["rounds"][0]["kind"] == "judge", "build#round-authorship"
        assert st_paused["rounds"][0]["report"]["became"] == "Applied round 1"
        assert st_paused["notes"][0]["author"] == "judge" and st_paused["notes"][0]["source"] is None
        assert st_paused["judge"]["judge_rounds_streak"] == 2

        # `runweld next --json` surfaces checkpoint `max-auto-rounds` with explicit `--grant-round` + judge override!
        nxt_cap = json.loads(run_cli(["next", "cap-demo", "--json"], cwd=tree_k, state_dir=sdir, check=True).stdout)
        assert nxt_cap["actions"][0]["checkpoint"] == "max-auto-rounds", nxt_cap["actions"]
        cmds = [a.get("command", "") for a in nxt_cap["actions"]]
        assert any("runweld run cap-demo --grant-round" in c for c in cmds), cmds
        assert any("runweld judge verdict pass cap-demo" in c for c in cmds), cmds

        # Plain drive_task() without explicit grant_round MUST NOT bypass the max_auto_rounds guard!
        r_still_blocked = await orch_cap.drive_task(tref_k)
        assert r_still_blocked["ok"] and r_still_blocked["outcome"] == "waiting_human" and r_still_blocked["stage"] == "judge", r_still_blocked
        st_still = load_state(tref_k)
        assert st_still["judge"]["auto_rounds_extra"] == 0
        assert st_still["build_blocker"] and st_still["build_blocker"]["reason"] == "max_auto_rounds"
        human_note = json.loads(run_cli(
            ["human-gate", "note", "add", "--text", "Separate human feedback", "--cause", "bug", "--json"],
            cwd=tree_k, state_dir=sdir, check=True,
        ).stdout)

        comment = "  Owner review — détail  \n\n\n    Keep this indentation  \n"
        try:
            r2 = json.loads(run_cli(
                ["run", "cap-demo", "--grant-round", "--owner-comment", comment,
                 "--runner-bin", f"codex={cap_codex}", "--json"],
                cwd=tree_k, state_dir=sdir, check=True,
            ).stdout)
            assert r2["ok"] and r2["outcome"] == "waiting_human" and r2["stage"] == "judge", r2
            st_capped_again = load_state(tref_k)
            assert st_capped_again["judge"]["auto_rounds_extra"] == 1 and len(st_capped_again["rounds"]) == 2
            assert st_capped_again["build_blocker"]["reason"] == "max_auto_rounds"
            r3 = json.loads(run_cli(
                ["run", "cap-demo", "--grant-round", "--runner-bin", f"codex={cap_codex}", "--json"],
                cwd=tree_k, state_dir=sdir, check=True,
            ).stdout)
        finally:
            run_cli(["daemon", "stop"], cwd=tree_k, state_dir=sdir, check=True)
        assert r3["ok"] and r3["outcome"] == "waiting_human" and r3["stage"] == "human-gate", r3
        st_hg = load_state(tref_k)
        assert st_hg["judge"]["auto_rounds_extra"] == 2
        assert len(st_hg["rounds"]) == 3
        assert st_hg["rounds"][1]["kind"] == "judge" and st_hg["rounds"][1]["notes"] == [2, 3]
        assert st_hg["rounds"][1]["owner_comment"] == comment
        worker_prompt = (tdir_k / ".round-2-prompt").read_bytes()
        assert worker_prompt.count(b"## Owner comment") == 1
        assert ("- Note #2 [bug]: Fix polish item 2\n- Note #3 [off-plan]: Preserve the interface\n\n"
                f"## Owner comment\n\n{comment}\n\n").encode() in worker_prompt
        assert "owner_comment" not in st_hg["rounds"][2]
        assert b"## Owner comment" not in (tdir_k / ".round-3-prompt").read_bytes()
        assert next(n for n in st_hg["notes"] if n["n"] == human_note["n"]) == human_note
        land = st_hg["judge"]["land"]
        assert land["recorded"]["head"] == land["verified"]["head"] == land["backups"][-1]["head"]
        assert land["recorded"]["summary"] == "Retained the feature and separate round fixes."

        # ------------------------------------------------------------------
        # 4. report.md formatting polish (no raw approval dicts, compact artifacts/ summary)
        # ------------------------------------------------------------------
        for i in range(60):
            (tdir_k / "artifacts" / f"extra-{i}.png").write_bytes(b"\x89PNG\r\n\x1a\nx")
        (tdir_k / "artifacts" / "proto.html").write_text("<p>p</p>", encoding="utf-8")
        (tdir_k / "artifacts" / "run.log").write_text("ok\n", encoding="utf-8")

        report_md = render_task_report(tref_k, st_hg)
        assert "approved={" not in report_md and "'digest':" not in report_md, report_md
        assert 'by Oleg ("plan ok")' in report_md, report_md
        assert "extra-59.png" not in report_md, "artifacts/ must be summarized, not dumped file-by-file"
        assert "artifacts/" in report_md and "screenshots" in report_md, report_md


class TestStage6StageDPolish(unittest.TestCase):
    def test_stage6_stage_d_polish(self) -> None:
        asyncio.run(_run_stage6_stage_d_polish())


if __name__ == "__main__":
    unittest.main()
