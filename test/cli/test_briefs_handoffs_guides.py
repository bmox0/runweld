"""Tests for planner briefs, handoff synthesis/deduplication, guide command validation, result summaries, and failure diagnostics."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from runweld.cli.commands.runtime_ops import _fmt_run_lines
from runweld.cli.parser import build_parser
from runweld.core.io import sha256_text
from runweld.core.structured import (
    GUIDE_CLI_COMMANDS,
    StructuredValidationError,
    discover_worktree_cli_commands,
    summarize_structured_result,
    validate_guide_commands,
    validate_lander,
)
from runweld.engine import structured as engine_structured
from runweld.engine.handoff import is_state_synthesized_handoff
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import (
    classify_task_status,
    default_resume_command,
    record_run_failure,
    task_runtime_diagnostics,
    worker_result,
    write_run_status,
)
from runweld.engine.worker import worker_result_path
from runweld.git_ops.verify import head_sha
from runweld.prompts import render_prompt
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref
from cli_helpers import complete_clarify, init_state_env, make_repo, onboard_repo, run_cli, stop_test_runtime


def write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


async def _run_suite() -> None:
    # ------------------------------------------------------------------
    # Part 3: validate_guide_commands, validate_lander, and lander prompt
    # ------------------------------------------------------------------
    assert engine_structured.GUIDE_CLI_COMMANDS is GUIDE_CLI_COMMANDS
    assert engine_structured.discover_worktree_cli_commands is discover_worktree_cli_commands
    assert engine_structured.validate_guide_commands is validate_guide_commands
    assert engine_structured.summarize_structured_result is summarize_structured_result

    # Sync check: parser top-level commands == GUIDE_CLI_COMMANDS == check-links.py CLI_COMMANDS == AST discovery
    repo_root = Path(__file__).resolve().parents[2]
    parser = build_parser()
    subparsers_action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    parser_cmds = frozenset(subparsers_action.choices.keys())
    spec = importlib.util.spec_from_file_location("check_links_mod", repo_root / "scripts" / "check-links.py")
    assert spec is not None and spec.loader is not None
    check_links_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_links_mod)
    assert GUIDE_CLI_COMMANDS == parser_cmds, (GUIDE_CLI_COMMANDS ^ parser_cmds)
    assert check_links_mod.CLI_COMMANDS == parser_cmds, (check_links_mod.CLI_COMMANDS ^ parser_cmds)
    assert discover_worktree_cli_commands(repo_root) == parser_cmds, (
        discover_worktree_cli_commands(repo_root) ^ parser_cmds
    )
    assert validate_guide_commands("Inspect `runweld inbox status` and `runweld daemon status`.") == []

    # AST worktree command discovery: non-Runweld dir returns empty; synthetic worktree adds new command safely
    assert discover_worktree_cli_commands(None) == frozenset()
    with tempfile.TemporaryDirectory() as non_rw_dir, tempfile.TemporaryDirectory() as syn_rw_dir:
        assert discover_worktree_cli_commands(Path(non_rw_dir)) == frozenset()
        syn_root = Path(syn_rw_dir)
        syn_parser = syn_root / "src" / "runweld" / "cli" / "parser.py"
        syn_parser.parent.mkdir(parents=True, exist_ok=True)
        syn_parser.write_text(
            'def build(top):\n    top.add_parser("widget", help="manage widgets")\n    sub.add_parser("ignored")\n',
            encoding="utf-8",
        )
        syn_cmds = discover_worktree_cli_commands(syn_root)
        assert syn_cmds == frozenset({"widget"}), syn_cmds
        assert validate_guide_commands("Run `runweld widget status`.", extra_commands=syn_cmds) == []
        validated_syn = validate_lander(
            {"guide": "Run `runweld widget status`."},
            extra_cli_commands=syn_cmds,
        )
        assert validated_syn["guide"] == "Run `runweld widget status`."
        for still_bad in ("Run `runweld note my-task`.", "Run `runweld bogus status`."):
            try:
                validate_lander({"guide": still_bad}, extra_cli_commands=syn_cmds)
            except StructuredValidationError:
                pass
            else:
                raise AssertionError(f"validate_lander should still reject {still_bad!r}")

    # Valid guide commands (fenced, inline, multiline continuations, comments, quoted semicolons)
    valid_guide = """# Review Guide

Check `src/app.py` and respond in plain language, or use exact commands:

- Inspect: `runweld next my-task`
- Accept inline: `runweld approve my-task --revision rev123 --by "Oleg" --words "looks good; ship it"`
- Accept via stage command: `runweld human-gate accept my-task --page-revision rev123 --by "Oleg" --words "accepted"`
- Edit/drop note: `runweld human-gate note edit 1 my-task --text "clarified"` and `runweld human-gate note drop 1 my-task`

```sh
# Comments inside fenced blocks are ignored, even if they mention anything
runweld human-gate note add my-task \\
  --text "<feedback>" \\
  --cause <cause> && runweld build round start my-task --run --detach
runweld human-gate note add my-task --text "Fix spacing" --cause feel-ui; runweld next my-task
```
"""
    assert validate_guide_commands(valid_guide) == [], validate_guide_commands(valid_guide)
    validated_l = validate_lander({"guide": valid_guide, "merge_message": None, "commits_shaped": True})
    assert validated_l["guide"] == valid_guide.strip()

    # Invalid guide commands
    bad_cases = [
        ("```sh\nrunweld note my-task --text 'fix'\n```", "runweld human-gate note add"),
        ("Leave feedback with `runweld note my-task`.", "runweld human-gate note add"),
        ("Run runweld note my-task to request changes.", "runweld human-gate note add"),
        ("```sh\nrunweld feedback my-task\n```", "unknown command"),
        ("Accept with `runweld approve my-task`.", "--revision"),
        ("Accept with `runweld approve my-task --revision rev1`.", "--by"),
        ("Accept with `runweld human-gate accept my-task --by Oleg --words ok`.", "--page-revision"),
        ("```sh\nrunweld human-gate note my-task --text 'fix' --cause bug\n```", "valid subcommand"),
        ("```sh\nrunweld human-gate note add my-task --text 'fix'\n```", "--cause"),
        ("```sh\nrunweld human-gate note add my-task --cause bug\n```", "--text"),
        ("```sh\nrunweld human-gate note add my-task --text 'fix' --cause invalid-cause\n```", "invalid `--cause`"),
    ]
    for bad_guide, expected_substr in bad_cases:
        errs = validate_guide_commands(bad_guide)
        assert errs and any(expected_substr in e for e in errs), (bad_guide, expected_substr, errs)
        try:
            validate_lander({"guide": bad_guide})
        except StructuredValidationError as exc:
            assert any(expected_substr in e for e in exc.errors), (bad_guide, exc.errors)
        else:
            raise AssertionError(f"validate_lander should have rejected: {bad_guide!r}")

    # Verify lander prompt renders valid commands and NEVER contains forbidden phrases
    lander_prompt = render_prompt(
        "lander",
        task_id="demo-task",
        executor="codex / gpt-5.4",
        goal="Ship feature",
        worktree="/tmp/wt",
        branch="task/demo-task",
        base_sha="abc1234",
        head="def5678",
        finish_how="ff-only",
        finish_target="main",
        spec_file="/tmp/spec.md",
        plan_file="/tmp/plan.md",
        knowledge_block="",
        verdict_summary="pass",
        manual_cases_block="- None",
        decisions_block="- None",
        output_instructions="emit json",
    )
    assert "runweld cli" not in lander_prompt.lower(), lander_prompt
    assert "orchestrator" not in lander_prompt.lower(), lander_prompt
    assert "runweld next demo-task" in lander_prompt
    assert 'runweld approve demo-task --revision <rev> --by "<Human>" --words "<acceptance>"' in lander_prompt
    assert 'runweld human-gate note add demo-task --text "<feedback>" --cause <cause>' in lander_prompt
    assert "runweld build round start demo-task --run --detach" in lander_prompt
    assert validate_guide_commands(lander_prompt) == [], validate_guide_commands(lander_prompt)

    # ------------------------------------------------------------------
    # Part 4: summarize_structured_result unit coverage
    # ------------------------------------------------------------------
    long_q = "Q" * 170
    b_full, b_short = summarize_structured_result({"status": "blocked", "reason": "needs_grant", "question": long_q})
    assert b_full == f"blocked (needs_grant): {long_q}"
    assert b_short == f"blocked (needs_grant): {'Q' * 140}"

    assert summarize_structured_result({"summary": "\n  Reviewer clean\nLine 2"}) == ("Reviewer clean", "Reviewer clean")
    assert summarize_structured_result({"settled": "Settled choice"}) == ("Settled choice", "Settled choice")
    assert summarize_structured_result({"became": "Added helper"}) == ("Added helper", "Added helper")
    assert summarize_structured_result({"reply": "Hello human\nMore"}) == ("Hello human", "Hello human")

    assert summarize_structured_result({"verdict": "pass", "report": "All green.\nDetails."}) == (
        "pass: All green.",
        "pass: All green.",
    )
    assert summarize_structured_result({"verdict": "round", "report": ""}) == ("round", "round")

    # Lander priority: history_note > merge_message > guide > default
    assert summarize_structured_result(
        {"guide": "# Guide Title\nBody", "merge_message": "Merge title", "history_note": "Single commit"}
    ) == ("Single commit", "Single commit")
    assert summarize_structured_result(
        {"guide": "# Guide Title\nBody", "merge_message": "Merge title\nDetails", "history_note": None}
    ) == ("Merge title", "Merge title")
    assert summarize_structured_result(
        {"guide": "## Review Guide — demo\nBody", "merge_message": None, "history_note": None}
    ) == ("Review Guide — demo", "Review Guide — demo")
    assert summarize_structured_result({"guide": "   ", "merge_message": None, "history_note": None}) == (
        "Landed commits and drafted human review guide",
        "Landed commits and drafted human review guide",
    )

    # Verifier counts when summary empty
    assert summarize_structured_result(
        {"summary": "", "results": [{"case": 1, "outcome": "passed"}, {"case": 2, "outcome": "passed"}]}
    ) == ("Verified 2/2 Done case(s)", "Verified 2/2 Done case(s)")
    assert summarize_structured_result(
        {
            "summary": "",
            "results": [
                {"case": 1, "outcome": "passed"},
                {"case": 2, "outcome": "failed"},
                {"case": 3, "outcome": "not-reached"},
            ],
        }
    ) == (
        "Verified 1/3 Done case(s) (1 failed, 1 not-reached)",
        "Verified 1/3 Done case(s) (1 failed, 1 not-reached)",
    )

    # Failure dicts NEVER fall back to raw_text JSON fences
    assert summarize_structured_result(
        {"application_error": "Branch moved during worker run\nDetails"},
        raw_text='```json\n{"verdict": "pass"}\n```',
        error="other error",
    ) == ("Branch moved during worker run", "Branch moved during worker run")
    assert summarize_structured_result(
        {"repair_errors": ["missing field"], "text": "```json\n{}\n```"},
        raw_text="```json\n{}\n```",
        error="lander validation failed: missing field",
    ) == ("lander validation failed: missing field", "lander validation failed: missing field")

    # Fallback on raw_text strips fences and bare JSON punctuation
    assert summarize_structured_result(None, raw_text='```json\n{"a": 1}\n```') == ("", "")
    assert summarize_structured_result(None, raw_text='```\n{\n}\n```\nPlain prose summary\nMore') == (
        "Plain prose summary",
        "Plain prose summary",
    )
    assert summarize_structured_result(None, raw_text="```json\n{\n") == ("", "")

    # ------------------------------------------------------------------
    # Part 5a: default_resume_command unit checks
    # ------------------------------------------------------------------
    assert default_resume_command("t1", "clarify", step="prep (clarify)") == "runweld run t1 --prep --detach"
    assert default_resume_command("t1", "prototype", step="prep (prototype)") == "runweld run t1 --prep --detach"
    assert default_resume_command("t1", "clarify", step="clarify/prep-clarify-1") == "runweld run t1 --prep --detach"
    assert default_resume_command("t1", "clarify", step="prep-clarify-2") == "runweld run t1 --prep --detach"
    assert default_resume_command("t1", "clarify", step="scout-1-auth") == "runweld run t1 --prep --detach"
    assert default_resume_command("t1", "plan", step="plan draft") == "runweld run t1 --detach"
    assert default_resume_command("t1", "build", step="build") == "runweld run t1 --detach"
    assert default_resume_command("t1", "review", step="review/review-1") == "runweld run t1 --detach"
    assert default_resume_command("t1", "judge", step="judge/judge-1") == "runweld run t1 --detach"

    # ------------------------------------------------------------------
    # End-to-end workspace tests for Parts 1, 2, 4, and 5
    # ------------------------------------------------------------------
    with ExitStack() as cleanup:
        tmp = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
        sdir = init_state_env(tmp)
        repo = make_repo(tmp)
        onboard_repo(repo, state_dir=sdir)
        cleanup.callback(stop_test_runtime, repo, sdir)

        def cli(*args, cwd=repo, check=True):
            return run_cli(list(args), cwd=cwd, state_dir=sdir, check=check)

        def start_task(tid: str, *, bug: bool = False):
            cmd = ["task", "start", tid, "--goal", f"Goal for {tid}", "--json"]
            if bug:
                cmd.insert(3, "--bug")
            started = json.loads(cli(*cmd).stdout)
            return resolve_task_ref(task_id=tid, cwd=Path(started["worktree"]))

        # --------------------------------------------------------------
        # Part 2a: Failed clarify/prototype validation must NOT write handoff.md
        # --------------------------------------------------------------
        t_fail_val = start_task("fail-val")
        cli("clarify", "start", "fail-val", cwd=t_fail_val.worktree)
        cli("clarify", "save", "fail-val", "--question", "Unanswered question?", cwd=t_fail_val.worktree)
        bad_ap = cli("approve", "fail-val", "--by", "Oleg", "--words", "premature", "--no-auto", cwd=t_fail_val.worktree, check=False)
        assert bad_ap.returncode != 0, bad_ap.stdout
        assert not (t_fail_val.task_dir / "handoff.md").exists(), "failed clarify approval must not write handoff.md"
        st_fv = load_state(t_fail_val)
        assert st_fv["stage"] == "clarify"
        assert (st_fv.get("planner_session") or {}).get("stage") != "prototype", st_fv.get("planner_session")

        # Rejected skip at Clarify cannot create a handoff or advance the task.
        cli("clarify", "save", "fail-val", "--clear-questions", "--answer", "Use the existing UI", cwd=t_fail_val.worktree)
        skip_clarify = cli("skip", "fail-val", "--reason", "Skip clarify", "--no-auto", cwd=t_fail_val.worktree, check=False)
        assert skip_clarify.returncode != 0, skip_clarify.stdout
        assert load_state(t_fail_val)["stage"] == "clarify"
        assert not (t_fail_val.task_dir / "handoff.md").exists()

        # Failed prototype approval (missing artifact) must NOT write handoff.md or mutate planner_session.stage
        cli("clarify", "done", "fail-val", "--result", "Use the existing UI", "--by", "Oleg", "--words", "ok", cwd=t_fail_val.worktree)
        cli("prototype", "start", "fail-val", cwd=t_fail_val.worktree)
        bad_proto = cli("approve", "fail-val", "--by", "Oleg", "--words", "ok", "--no-auto", cwd=t_fail_val.worktree, check=False)
        assert bad_proto.returncode != 0, bad_proto.stdout
        assert not (t_fail_val.task_dir / "handoff.md").exists(), "failed prototype approval must not write handoff.md"
        assert (load_state(t_fail_val).get("planner_session") or {}).get("stage") != "plan"

        # --------------------------------------------------------------
        # Part 2b: Feature clarify approval -> post-transition handoff.md + skip refresh
        # --------------------------------------------------------------
        t_ho = start_task("ho-dedup")
        cli("clarify", "start", "ho-dedup", cwd=t_ho.worktree)
        cli(
            "clarify", "save", "ho-dedup",
            "--question", "Which token format?",
            "--answer", "UNIQUE_QA_MARKER_42 opaque tokens",
            "--result", "Use opaque tokens (UNIQUE_QA_MARKER_42)",
            cwd=t_ho.worktree,
        )
        ap_c = json.loads(
            cli("approve", "ho-dedup", "--by", "Oleg", "--words", "clarify approved", "--no-auto", "--json", cwd=t_ho.worktree).stdout
        )
        assert ap_c["ok"] and ap_c["stage"] == "prototype", ap_c
        ho_path = t_ho.task_dir / "handoff.md"
        ho_md_after_clarify = ho_path.read_text(encoding="utf-8")
        assert "- **Stage:** `prototype`" in ho_md_after_clarify, ho_md_after_clarify
        assert "## Clarify (done)" in ho_md_after_clarify, ho_md_after_clarify
        assert '- **Confirmed by:** Oleg ("clarify approved")' in ho_md_after_clarify, ho_md_after_clarify
        st_ho = load_state(t_ho)
        assert st_ho["handoff"]["custom"] is False
        assert st_ho["handoff"]["from_stage"] == "clarify"
        assert st_ho["handoff"]["to_stage"] == "prototype"
        assert st_ho["handoff"]["summary"] == "Use opaque tokens (UNIQUE_QA_MARKER_42)"
        assert st_ho["handoff"]["digest"] == sha256_text(ho_md_after_clarify)
        assert is_state_synthesized_handoff(t_ho, st_ho, ho_md_after_clarify) is True

        # Legacy fallback check (pre-custom/digest metadata)
        legacy_st = {**st_ho, "handoff": {"count": 1, "from_stage": "clarify", "summary": "old"}}
        assert is_state_synthesized_handoff(t_ho, legacy_st, ho_md_after_clarify) is True
        assert is_state_synthesized_handoff(t_ho, legacy_st, "# Custom note\nOnly prose\n") is False

        # Skip prototype -> refreshes state-synthesized handoff.md to Stage: plan & Prototype (skipped)
        sk_p = json.loads(
            cli("skip", "ho-dedup", "--reason", "No UI preview needed", "--no-auto", "--json", cwd=t_ho.worktree).stdout
        )
        assert sk_p["ok"] and sk_p["stage"] == "plan", sk_p
        ho_md_after_skip = ho_path.read_text(encoding="utf-8")
        assert "- **Stage:** `plan`" in ho_md_after_skip, ho_md_after_skip
        assert "## Prototype (skipped)" in ho_md_after_skip, ho_md_after_skip
        assert "No UI preview needed" in ho_md_after_skip, ho_md_after_skip
        st_after_skip = load_state(t_ho)
        assert st_after_skip["handoff"]["from_stage"] == "prototype"
        assert st_after_skip["handoff"]["to_stage"] == "plan"
        assert any("prototype -> plan (stage-skip)" in h.get("detail", "") for h in st_after_skip["history"])

        # --------------------------------------------------------------
        # Part 2c: Bug clarify approval + Prototype approval post-transition handoff
        # --------------------------------------------------------------
        t_bug = start_task("bug-ho", bug=True)
        red_test = t_bug.task_dir / "artifacts" / "repro.txt"
        red_test.parent.mkdir(parents=True, exist_ok=True)
        red_test.write_text("FAIL: crash\n", encoding="utf-8")
        cli("clarify", "bug", "start", "bug-ho", cwd=t_bug.worktree)
        cli("clarify", "bug", "save", "bug-ho", "--result", "Reproduced crash on empty input", cwd=t_bug.worktree)
        ap_bug = json.loads(
            cli(
                "approve", "bug-ho",
                "--command", "pytest -k crash",
                "--artifact", str(red_test),
                "--by", "Oleg", "--words", "repro confirmed",
                "--no-auto", "--json",
                cwd=t_bug.worktree,
            ).stdout
        )
        assert ap_bug["ok"] and ap_bug["stage"] == "plan", ap_bug
        bug_ho_md = (t_bug.task_dir / "handoff.md").read_text(encoding="utf-8")
        assert "- **Stage:** `plan`" in bug_ho_md, bug_ho_md
        assert "## Bug Reproduction (done)" in bug_ho_md, bug_ho_md
        assert '- **Confirmed by:** Oleg ("repro confirmed")' in bug_ho_md, bug_ho_md
        assert "`pytest -k crash`" in bug_ho_md, bug_ho_md
        st_bug = load_state(t_bug)
        assert st_bug["handoff"]["from_stage"] == "clarify" and st_bug["handoff"]["to_stage"] == "plan"

        t_proto = start_task("proto-ho")
        cli("clarify", "start", "proto-ho", cwd=t_proto.worktree)
        cli("approve", "proto-ho", "--by", "Oleg", "--words", "clarify ok", "--no-auto", cwd=t_proto.worktree)
        proto_art = t_proto.task_dir / "artifacts" / "demo.html"
        proto_art.parent.mkdir(parents=True, exist_ok=True)
        proto_art.write_text("<h1>Demo</h1>\n", encoding="utf-8")
        cli("prototype", "start", "proto-ho", cwd=t_proto.worktree)
        cli("prototype", "save", "proto-ho", "--artifact", str(proto_art), "--result", "Inline drawer chosen", cwd=t_proto.worktree)
        ap_pr = json.loads(
            cli("approve", "proto-ho", "--by", "Oleg", "--words", "proto approved", "--no-auto", "--json", cwd=t_proto.worktree).stdout
        )
        assert ap_pr["ok"] and ap_pr["stage"] == "plan", ap_pr
        pr_ho_md = (t_proto.task_dir / "handoff.md").read_text(encoding="utf-8")
        assert "- **Stage:** `plan`" in pr_ho_md, pr_ho_md
        assert "## Prototype (done)" in pr_ho_md, pr_ho_md
        assert load_state(t_proto)["handoff"]["summary"] == "Inline drawer chosen"

        # Custom handoff is left untouched by skip_stage
        t_cust_skip = start_task("cust-skip")
        cli("clarify", "start", "cust-skip", cwd=t_cust_skip.worktree)
        cli("approve", "cust-skip", "--by", "Oleg", "--words", "ok", "--no-auto", cwd=t_cust_skip.worktree)
        cli("handoff", "cust-skip", "--text", "# Hand-crafted Handoff\n\nKEEP_EXACT_CUSTOM_TEXT", cwd=t_cust_skip.worktree)
        cli("skip", "cust-skip", "--reason", "no proto", "--no-auto", cwd=t_cust_skip.worktree)
        assert "KEEP_EXACT_CUSTOM_TEXT" in (t_cust_skip.task_dir / "handoff.md").read_text(encoding="utf-8")

        # --------------------------------------------------------------
        # Part 1: Planner Brief Q&A Deduplication (synthesized vs extra_summary vs custom vs edited)
        # --------------------------------------------------------------
        captured_prompts: list[str] = []

        async def fake_planner_worker(ref, attempt, req, _on_event):
            captured_prompts.append(req.prompt)
            rpath = worker_result_path(ref, attempt["id"])
            rpath.parent.mkdir(parents=True, exist_ok=True)
            rpath.write_text(json.dumps({"output_head": head_sha(ref.worktree)}), encoding="utf-8")
            payload = {
                "reply": "Acknowledged context.",
                "action": "ask_human",
                "stage_action": "continue",
                "questions": [],
            }
            return RunResult(ok=True, text="```json\n" + json.dumps(payload) + "\n```")

        fake_codex = write_exec(tmp / "fake-codex", "import sys; print('codex 1.0')\n")
        orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)})

        # 1a. Pure state-synthesized handoff -> NO duplicate Q&A in Planner brief!
        with patch("runweld.engine.worker.run_worker", fake_planner_worker):
            r1 = await orch.drive_task(t_ho, message="Draft plan please")
        assert r1["ok"], r1
        p1 = captured_prompts[-1]
        assert "## Handoff from previous context" not in p1, p1
        assert "## Durable task context (from state.json)" in p1, p1
        assert p1.count("UNIQUE_QA_MARKER_42") == 2, (
            f"expected UNIQUE_QA_MARKER_42 once in Settled result and once in Recorded Q&A (not duplicated by handoff.md), got {p1.count('UNIQUE_QA_MARKER_42')}"
        )
        # Ensure `runweld next --details --json` still exposes full handoff.md
        nxt = json.loads(cli("next", "ho-dedup", "--details", "--json", cwd=t_ho.worktree).stdout)
        assert "UNIQUE_QA_MARKER_42" in (nxt.get("context", {}).get("handoff_md") or "")

        # 1b. State-synthesized handoff WITH unique extra_summary -> includes `## Handoff Summary` only
        cli("handoff", "ho-dedup", "--summary", "EXTRA_UNIQUE_HINT_99", cwd=t_ho.worktree)
        assert load_state(t_ho)["handoff"]["extra_summary"] == "EXTRA_UNIQUE_HINT_99"
        with patch("runweld.engine.worker.run_worker", fake_planner_worker):
            r2 = await orch.drive_task(t_ho, message="Continue planning")
        assert r2["ok"], r2
        p2 = captured_prompts[-1]
        assert "## Handoff from previous context" not in p2, p2
        assert "## Handoff Summary\n\nEXTRA_UNIQUE_HINT_99" in p2, p2
        assert p2.count("UNIQUE_QA_MARKER_42") == 2

        # 1c. Manually edited handoff.md on disk -> digest mismatch -> preserved as `## Handoff from previous context`
        ho_path.write_text(ho_path.read_text(encoding="utf-8") + "\nMANUAL_DISK_EDIT_88\n", encoding="utf-8")
        assert is_state_synthesized_handoff(t_ho, load_state(t_ho), ho_path.read_text(encoding="utf-8")) is False
        with patch("runweld.engine.worker.run_worker", fake_planner_worker):
            r3 = await orch.drive_task(t_ho, message="Incorporate edit")
        assert r3["ok"], r3
        p3 = captured_prompts[-1]
        assert "## Handoff from previous context" in p3 and "MANUAL_DISK_EDIT_88" in p3, p3

        # 1d. Custom `--text` handoff -> preserved as `## Handoff from previous context`
        cli("handoff", "ho-dedup", "--text", "# Custom\n\nCUSTOM_FLAG_CONTEXT_77", cwd=t_ho.worktree)
        assert load_state(t_ho)["handoff"]["custom"] is True
        with patch("runweld.engine.worker.run_worker", fake_planner_worker):
            r4 = await orch.drive_task(t_ho, message="Use custom handoff")
        assert r4["ok"], r4
        p4 = captured_prompts[-1]
        assert "## Handoff from previous context" in p4 and "CUSTOM_FLAG_CONTEXT_77" in p4, p4

        # --------------------------------------------------------------
        # Part 4b: _finish_agent_attempt & legacy worker_result fallback
        # --------------------------------------------------------------
        t_sum = start_task("sum-check")
        att_j = db.insert_attempt(
            t_sum.pk, stage="judge", subkey="judge-c1", role="judge",
            provider="codex", model="gpt-5.4", status="running",
        )
        raw_judge_out = '```json\n{"verdict": "pass", "report": "Checks and diff look clean."}\n```'
        fin_j = orch._finish_agent_attempt(
            t_sum,
            att_j,
            RunResult(ok=True, text=raw_judge_out),
            status="done",
            result={"verdict": "pass", "report": "Checks and diff look clean."},
        )
        assert fin_j["summary"] == "pass: Checks and diff look clean.", fin_j
        tl_lines = [
            json.loads(line)
            for line in (t_sum.task_dir / "logs" / "orchestrator.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        wf_ev = next(e for e in reversed(tl_lines) if e.get("kind") == "worker.finished" and e.get("attempt_id") == att_j["id"])
        assert wf_ev["summary"] == "pass: Checks and diff look clean.", wf_ev

        # Legacy SQLite row with literal "```json" summary recovers cleanly via worker_result()
        att_leg = db.insert_attempt(
            t_sum.pk, stage="judge", subkey="land-1", role="lander",
            provider="codex", model="gpt-5.4", status="running",
        )
        db.finish_attempt(
            att_leg["id"],
            status="done",
            summary="```json",
            result_json={"guide": "# Review Guide — sum-check\nBody", "merge_message": None, "history_note": None},
        )
        leg_row = next(a for a in db.list_attempts(t_sum.pk) if a["id"] == att_leg["id"])
        wr = worker_result(t_sum, leg_row)
        assert wr["summary"] == "Review Guide — sum-check", wr

        # --------------------------------------------------------------
        # Part 5b: Pre-attempt failure clarity, next_action, diagnostics, and inspection guard
        # --------------------------------------------------------------
        t_pre = start_task("pre-fail")
        orch_missing = TaskOrchestrator(binary_overrides={"codex": "/nonexistent/missing-codex-bin"})
        pre_res = await orch_missing.drive_task(t_pre, prep=True)
        assert pre_res["outcome"] == "failed", pre_res
        assert pre_res["workers_started"] == 0, pre_res
        assert pre_res["next_action"] == "runweld run pre-fail --prep --detach", pre_res
        assert "(0 workers started)" in pre_res["reason"], pre_res
        run_log = Path(pre_res["log_path"]).read_text(encoding="utf-8")
        assert "(0 workers started)" in run_log, run_log
        assert "Next: runweld run pre-fail --prep --detach" in run_log, run_log
        assert "  workers: 0 started" in _fmt_run_lines(pre_res), _fmt_run_lines(pre_res)

        pre_tl = [
            json.loads(line)
            for line in (t_pre.task_dir / "logs" / "orchestrator.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        rf_ev = next(e for e in reversed(pre_tl) if e.get("kind") == "run.finished")
        assert rf_ev.get("workers_started") == 0, rf_ev

        st_pre = load_state(t_pre)
        disp_pre = classify_task_status(t_pre, st_pre)
        assert disp_pre["workers_started"] == 0, disp_pre
        assert "(0 workers started)" in disp_pre["reason"], disp_pre
        assert disp_pre["next_action"] == "runweld run pre-fail --prep --detach", disp_pre
        diag_pre = task_runtime_diagnostics(t_pre, st_pre, disp=disp_pre)
        assert diag_pre["workers_started"] == 0, diag_pre

        # Non-zero worker failure: does NOT claim (0 workers started)
        t_one = start_task("one-fail")
        complete_clarify("one-fail", result="Fixture intent for plan drafting", cwd=t_one.worktree, state_dir=sdir)
        cli("prototype", "skip", "one-fail", "--by", "Oleg", "--words", "skip", cwd=t_one.worktree)

        async def failing_worker(_ref, _attempt, _req, _on_event):
            return RunResult(ok=False, error="worker boom")

        with patch("runweld.engine.worker.run_worker", failing_worker):
            one_res = await orch.drive_task(t_one)
        assert one_res["outcome"] == "failed", one_res
        assert one_res["workers_started"] == 1, one_res
        assert one_res["next_action"] == "runweld run one-fail --detach", one_res
        assert "(0 workers started)" not in one_res["reason"], one_res
        assert "  workers: 0 started" not in _fmt_run_lines(one_res)
        st_one = load_state(t_one)
        disp_one = classify_task_status(t_one, st_one)
        assert "workers_started" not in disp_one and "(0 workers started)" not in disp_one["reason"], disp_one
        assert task_runtime_diagnostics(t_one, st_one, disp=disp_one)["workers_started"] == 1

        # Inspection failure NEVER says (0 workers started) and keeps --clear-blocker
        t_insp = start_task("insp-guard")
        write_run_status(
            t_insp,
            {"outcome": "running", "step": "plan draft", "prior_attempt_id": 0, "pid": os.getpid(), "token": "expired"},
        )
        record_run_failure(t_insp, "plan draft", "Interrupted step", workers_started=0)
        insp_log = (t_insp.task_dir / "logs" / "run.log").read_text(encoding="utf-8")
        assert "(0 workers started)" not in insp_log, insp_log
        disp_insp = classify_task_status(t_insp, load_state(t_insp))
        assert disp_insp["next_action"] == "runweld run insp-guard --clear-blocker", disp_insp
        assert "(0 workers started)" not in disp_insp["reason"], disp_insp
        assert "workers_started" not in disp_insp, disp_insp


class TestRunweldBriefsHandoffsGuides(unittest.TestCase):
    def test_briefs_handoffs_and_guides(self) -> None:
        asyncio.run(_run_suite())

    def test_visual_design_verification_prompts_and_guides(self) -> None:
        """[build#visual-design-verification] Prompts and workflow guides document opt-in visual checks and phase scoping."""
        repo_root = Path(__file__).resolve().parents[2]
        verifier_prompt = (repo_root / "resources" / "prompts" / "verifier.md").read_text(encoding="utf-8")
        judge_prompt = (repo_root / "resources" / "prompts" / "judge.md").read_text(encoding="utf-8")
        planner_prompt = (repo_root / "resources" / "prompts" / "planner.md").read_text(encoding="utf-8")
        impl_phase_prompt = (repo_root / "resources" / "prompts" / "implementer-phase.md").read_text(encoding="utf-8")
        impl_agent = (repo_root / "resources" / "agents" / "implementer.md").read_text(encoding="utf-8")
        verify_guide = (repo_root / "resources" / "workflow" / "verify" / "GUIDE.md").read_text(encoding="utf-8")
        build_guide = (repo_root / "resources" / "workflow" / "build" / "GUIDE.md").read_text(encoding="utf-8")
        judge_guide = (repo_root / "resources" / "workflow" / "build" / "references" / "judge.md").read_text(encoding="utf-8")
        plan_guide = (repo_root / "resources" / "workflow" / "plan" / "GUIDE.md").read_text(encoding="utf-8")
        run_contract = (repo_root / "resources" / "workflow" / "run-file" / "references" / "run-contract.md").read_text(encoding="utf-8")

        for doc in (verifier_prompt, verify_guide):
            low = doc.lower()
            assert "comparison" in low
            assert "missing_data" in low and "not_comparable" in low and "regression" in low
            assert "non-visual" in low

        for doc in (judge_prompt, judge_guide):
            low = doc.lower()
            assert "prototype" in low or "reference" in low
            assert "comparison" in low
            assert "evidence-owed" in low

        for doc in (planner_prompt, plan_guide, run_contract):
            low = doc.lower()
            assert "visual" in low
            assert "non-visual" in low

        for doc in (impl_phase_prompt, impl_agent, build_guide):
            low = doc.lower()
            assert "territory" in low
            assert "full-system" in low or "full e2e" in low or "full visual" in low


if __name__ == "__main__":
    unittest.main()
