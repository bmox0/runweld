"""Stage 5 dogfood hardening tests: codex sandboxes, large stdout, agy errors, route cleanup, prune TTL."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import stat
import tempfile
import unittest

from runweld.core.schema import resolve_role_executor
from runweld.engine.results import apply_result
from runweld.engine.runner import TaskOrchestrator, _sanitize_guide_markdown
from runweld.git_ops.verify import git_common_dir
from runweld.git_ops.worktree import cleanup_task_worktree
from runweld.runners.agy import AgyRunner
from runweld.runners.base import RunRequest
from runweld.runners.codex import CodexRunner, codex_args
from runweld.state import db
from runweld.state.store import load_state, mutate_state, read_task_run_toml, resolve_task_ref
from runweld.workflow.review import _review_assignment
from runweld.workflow.workspace import run_task_setup
from cli_helpers import complete_clarify, git_run, init_state_env, make_repo, onboard_repo, run_cli, stop_test_runtime


def write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


async def _run_stage5_dogfood_hardening() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td).resolve()
        sdir = init_state_env(tmp)
        repo = make_repo(tmp)
        (repo / ".gitignore").write_text("node_modules/\ndist/\n.env.local\n", encoding="utf-8")
        git_run(["add", ".gitignore"], cwd=repo)
        git_run(["commit", "-m", "chore: gitignore"], cwd=repo)
        fdir = onboard_repo(repo, state_dir=sdir)

        bins = tmp / "bins"
        bins.mkdir()

        # ------------------------------------------------------------------
        # 1. codex_args sandbox modes + large stdout line (> 64KB) token test
        # ------------------------------------------------------------------
        ro_args = codex_args(RunRequest(prompt="x", cwd=repo, read_only=True), last_file=tmp / "l.txt", effort=None)
        assert "-s" in ro_args and ro_args[ro_args.index("-s") + 1] == "read-only"
        assert not any("writable_roots" in a for a in ro_args)

        fa_args = codex_args(RunRequest(prompt="x", cwd=repo, read_only=False, full_access=True), last_file=tmp / "l.txt", effort=None)
        assert "-s" in fa_args and fa_args[fa_args.index("-s") + 1] == "danger-full-access"
        assert not any("sandbox_workspace_write" in a for a in fa_args)

        # read_only wins over full_access if both ever set
        both_args = codex_args(RunRequest(prompt="x", cwd=repo, read_only=True, full_access=True), last_file=tmp / "l.txt", effort=None)
        assert both_args[both_args.index("-s") + 1] == "read-only"

        ws_args = codex_args(RunRequest(prompt="x", cwd=repo, add_dirs=["/tmp/gitdir"]), last_file=tmp / "l.txt", effort=None)
        assert ws_args[ws_args.index("-s") + 1] == "workspace-write"
        assert any("/tmp/gitdir" in a for a in ws_args)

        # Test > 64KB single JSONL line does NOT crash CodexRunner or lose token usage
        big_codex = write_exec(
            bins / "big-codex",
            r'''
import json, sys
from pathlib import Path
_ = sys.stdin.read()
last_file = Path(sys.argv[sys.argv.index("-o") + 1])
print(json.dumps({"type": "thread.started", "thread_id": "t-big"}), flush=True)
big_out = "A" * 200000
print(json.dumps({"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "pnpm test", "exit_code": 0, "status": "completed", "aggregated_output": big_out}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "done-big"}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12345, "output_tokens": 678, "cached_input_tokens": 900}}), flush=True)
last_file.write_text("done-big", encoding="utf-8")
''',
        )
        big_res = await CodexRunner().run(RunRequest(prompt="hi", cwd=repo, binary_override=str(big_codex)))
        assert big_res.ok and big_res.text == "done-big", big_res
        assert big_res.usage.input_tokens == 12345 and big_res.usage.output_tokens == 678 and big_res.usage.cached_tokens == 900, big_res.usage

        # ------------------------------------------------------------------
        # 2. AgyRunner availableModels error + fast-fail on abrupt EOF
        # ------------------------------------------------------------------
        bad_model_agy = write_exec(
            bins / "agy-models",
            r'''
import json, sys
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
            "sessionId": "s1",
            "models": {"availableModels": [{"modelId": "gemini-3.8-pro"}, {"modelId": "claude-opus-4-6"}]},
        }}), flush=True)
    elif method == "session/set_model":
        model_id = (msg.get("params") or {}).get("modelId")
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown model ID: {model_id}"}}), flush=True)
''',
        )
        m_res = await AgyRunner().run(RunRequest(prompt="hi", cwd=repo, model="pro", binary_override=str(bad_model_agy)))
        assert not m_res.ok
        assert "Unknown model ID: pro" in m_res.error and "gemini-3.8-pro" in m_res.error and "claude-opus-4-6" in m_res.error, m_res.error

        crash_agy = write_exec(
            bins / "agy-crash",
            r'''
import json, sys
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1", "models": {"availableModels": []}}}), flush=True)
    elif method == "session/prompt":
        sys.stderr.write("boom\n")
        sys.exit(1)
''',
        )
        c_res = await AgyRunner().run(RunRequest(prompt="hi", cwd=repo, timeout_seconds=30.0, binary_override=str(crash_agy)))
        assert not c_res.ok and not c_res.timed_out and "boom" in c_res.error, c_res

        # ------------------------------------------------------------------
        # 3. [route] removed + legacy [route] ignored + mandatory --by/--words on skip
        # ------------------------------------------------------------------
        bad_start = run_cli(["task", "start", "bad-route", "--goal", "No route", "--clarify-route", "skip"], cwd=repo, state_dir=sdir)
        assert bad_start.returncode != 0 and "unrecognized arguments" in bad_start.stderr, bad_start.stderr

        # Legacy [route] in factory.toml and project.toml is silently ignored
        assert "[route]" not in (fdir / "factory.toml").read_text(encoding="utf-8")
        assert "[cleanup]" in (fdir / "factory.toml").read_text(encoding="utf-8")
        (fdir / "factory.toml").write_text((fdir / "factory.toml").read_text(encoding="utf-8") + '\n[route]\nclarify = "take"\nprototype = "ask"\n', encoding="utf-8")

        t1 = json.loads(run_cli(
            ["task", "start", "hardening-1", "--goal", "Stage C checks",
             "--primary", "gpt-6.2-astra", "--primary-provider", "codex",
             "--secondary", "gpt-6.2-sol", "--secondary-provider", "codex", "--json"],
            cwd=repo, state_dir=sdir, check=True,
        ).stdout)
        tree1, tdir1 = Path(t1["worktree"]), Path(t1["task_dir"])
        assert t1["stage"] == "clarify"
        assert "[route]" not in (tdir1 / "run.toml").read_text(encoding="utf-8")
        # Legacy [route] in run.toml must still parse cleanly without error
        (tdir1 / "run.toml").write_text((tdir1 / "run.toml").read_text(encoding="utf-8") + '\n[route]\nclarify = "take"\n', encoding="utf-8")
        parsed_run = read_task_run_toml(tdir1)
        assert "route" not in parsed_run

        # Clarify completion and Prototype skip require human confirmation
        bad_gs = run_cli(["clarify", "done", "--result", "Confirm notification behavior"], cwd=tree1, state_dir=sdir)
        assert bad_gs.returncode != 0 and "--by" in bad_gs.stderr and "--words" in bad_gs.stderr, bad_gs.stderr
        complete_clarify(result="Confirm notification behavior", cwd=tree1, state_dir=sdir)

        bad_ps = run_cli(["prototype", "skip", "--reason", "no human"], cwd=tree1, state_dir=sdir)
        assert bad_ps.returncode != 0 and "--by" in bad_ps.stderr and "--words" in bad_ps.stderr, bad_ps.stderr
        run_cli(["prototype", "skip", "--by", "Oleg", "--words", "skip proto"], cwd=tree1, state_dir=sdir, check=True)

        # ------------------------------------------------------------------
        # 4. Worktree git_common_dir passed to implementer & danger-full-access to verifier
        # ------------------------------------------------------------------
        recorded_args_file = tmp / "codex-invocations.jsonl"
        probe_codex = write_exec(
            bins / "probe-codex",
            f'''
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
last_file = Path(sys.argv[sys.argv.index("-o") + 1])
with open({str(recorded_args_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "prompt_head": prompt[:60]}}) + "\\n")
reply = json.dumps({{"probe": "ok"}})
print(json.dumps({{"type": "thread.started", "thread_id": "t-p"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "m1", "type": "agent_message", "text": reply}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}), flush=True)
last_file.write_text(reply, encoding="utf-8")
''',
        )
        tref1 = resolve_task_ref(cwd=tree1, task_id="hardening-1")
        git_run(["commit", "--allow-empty", "-m", "Sandbox probe review range"], cwd=tree1)
        review_head = git_run(["rev-parse", "HEAD"], cwd=tree1)
        with mutate_state(tref1) as mst:
            mst["stage"] = "review"
            mst["review"]["cycles"] = [{
                "id": 1, "head": review_head, "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
        st1 = load_state(tref1)
        assignment, commit_range, scope = _review_assignment(st1, st1["review"]["cycles"][-1], review_head, tree=tree1)
        review_target = {"assignment": assignment, "range": commit_range, "scope": scope,
                         "executor": resolve_role_executor(st1["run"], "reviewer", reviewer_scope=scope)}
        orch = TaskOrchestrator(binary_overrides={"codex": str(probe_codex)})
        for stage, subkey, role, read_only, full_access in (
            ("build", "phase-1", "implementer", False, None),
            ("build", "phase-1-ws", "implementer", False, False),
            ("review", "verify-c1", "verifier", False, True),
            ("review", f"review-{assignment}", "reviewer", True, None),
        ):
            is_review = role == "reviewer"
            attempt, result, parsed = await orch._run_structured_attempt(
                tref1, st1, stage=stage, subkey=subkey, role=role,
                schema_kind="reviewer" if is_review else "sandbox_probe",
                review_target=review_target if is_review else None,
                prompt=f"Probe {subkey}", validator=lambda output, _raw: output,
                read_only=read_only, full_access=full_access,
            )
            assert result.ok and parsed == {"probe": "ok"}, result
            assert apply_result(tref1, attempt, [])

        invocations = [json.loads(line) for line in recorded_args_file.read_text(encoding="utf-8").splitlines()]
        assert len(invocations) == 4
        impl_argv, impl_ws_argv, ver_argv, rev_argv = [i["argv"] for i in invocations]
        common_git = str(git_common_dir(tree1).resolve())
        assert impl_argv[impl_argv.index("-s") + 1] == "danger-full-access", impl_argv
        assert impl_ws_argv[impl_ws_argv.index("-s") + 1] == "workspace-write", impl_ws_argv
        assert any(common_git in a for a in impl_ws_argv), f"expected git_common_dir {common_git} in {impl_ws_argv}"
        assert ver_argv[ver_argv.index("-s") + 1] == "danger-full-access", ver_argv
        assert rev_argv[rev_argv.index("-s") + 1] == "read-only", rev_argv

        # Sanitizer strips sandbox:/ prefix cleanly
        assert _sanitize_guide_markdown("See [shot](sandbox:/Users/me/a.png)") == "See [shot](/Users/me/a.png)"

        # ------------------------------------------------------------------
        # 5. Compact alloc.setup_files & disposable caches cleanup
        # ------------------------------------------------------------------
        with mutate_state(tref1) as mst:
            mst["run"]["runtime"]["setup"] = (
                'python3 -c "from pathlib import Path; '
                '[Path(f\'node_modules/pkg/sub/f{i}.js\').parent.mkdir(parents=True, exist_ok=True) or '
                'Path(f\'node_modules/pkg/sub/f{i}.js\').write_text(\'x\') for i in range(50)]"'
            )
        st1 = load_state(tref1)
        run_task_setup(tref1, st1)
        assert st1["alloc"]["setup_files"] == ["node_modules"], f"expected single dir, got {st1['alloc']['setup_files']}"

        # Disposable build cache (dist/) is ignored cleanly, while unknown .env.local blocks cleanup
        (tree1 / "dist").mkdir()
        (tree1 / "dist" / "app.js").write_text("bundle", encoding="utf-8")
        (tree1 / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
        unknown = cleanup_task_worktree(tref1, st1)
        assert unknown == [".env.local"], f"expected only .env.local as unknown, got {unknown}"
        (tree1 / ".env.local").unlink()
        unknown2 = cleanup_task_worktree(tref1, st1)
        assert unknown2 == [], f"expected clean worktree removal, got {unknown2}"
        assert not tree1.exists()

        # ------------------------------------------------------------------
        # 6. Deterministic report.md + TTL retention + prune
        # ------------------------------------------------------------------
        (tdir1 / "briefs").mkdir(exist_ok=True)
        (tdir1 / "briefs" / "phase-1.md").write_text("# Brief\n", encoding="utf-8")
        (tdir1 / "logs").mkdir(exist_ok=True)
        (tdir1 / "logs" / "attempt-1.log").write_text("log\n", encoding="utf-8")
        (tdir1 / "artifacts").mkdir(exist_ok=True)
        (tdir1 / "artifacts" / "case-1.png").write_bytes(b"\x89PNG\r\n\x1a\nok")

        closed = json.loads(run_cli(["task", "cancel", "hardening-1", "--by", "Oleg", "--reason", "done testing", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert closed["status"] == "cancelled", closed
        assert (tdir1 / "report.md").is_file(), "report.md must be written on close"
        report_txt = (tdir1 / "report.md").read_text(encoding="utf-8")
        assert "hardening-1" in report_txt and "implementer" in report_txt and "verifier" in report_txt, report_txt
        assert (tdir1 / "briefs").is_dir() and (tdir1 / "logs").is_dir(), "fresh closed task keeps briefs/ and logs/"

        # Active task > 40 days old must NEVER be pruned
        t2 = json.loads(run_cli(["task", "start", "active-old", "--goal", "Stay active", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        tdir2 = Path(t2["task_dir"])
        (tdir2 / "briefs").mkdir(exist_ok=True)
        (tdir2 / "briefs" / "keep.md").write_text("keep", encoding="utf-8")

        # Fresh prune does nothing
        pr_fresh = json.loads(run_cli(["prune", "--days", "30", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert pr_fresh["pruned"] == [], pr_fresh
        assert (tdir1 / "briefs").is_dir()

        # Backdate both tasks by 45 days
        old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET updated_at = ?", (old_ts,))

        # Dry run previews without deleting
        pr_dry = json.loads(run_cli(["prune", "--days", "30", "--dry-run", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert len(pr_dry["pruned"]) == 1 and pr_dry["pruned"][0]["task_id"] == "hardening-1", pr_dry
        assert (tdir1 / "briefs").is_dir() and (tdir1 / "logs").is_dir()

        # Real prune removes ONLY expired closed task's briefs/ and logs/, preserves report.md + artifacts + active task!
        pr_real = json.loads(run_cli(["prune", "--days", "30", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert len(pr_real["pruned"]) == 1 and pr_real["pruned"][0]["task_id"] == "hardening-1", pr_real
        assert not (tdir1 / "briefs").exists() and not (tdir1 / "logs").exists()
        assert (tdir1 / "report.md").is_file() and (tdir1 / "artifacts" / "case-1.png").is_file()
        assert (tdir2 / "briefs" / "keep.md").is_file(), "active task must never be pruned"
        stop_test_runtime(repo, sdir)


class TestStage5DogfoodHardening(unittest.TestCase):
    def test_stage5_dogfood_hardening(self) -> None:
        asyncio.run(_run_stage5_dogfood_hardening())


if __name__ == "__main__":
    unittest.main()
