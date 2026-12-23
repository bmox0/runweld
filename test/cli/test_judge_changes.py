"""Tests for judge changes schema validation, CLI guard, mechanical downgrade, and review serialization."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import stat
import tempfile
import unittest

from runweld.core.structured import (
    StructuredValidationError,
    dedupe_judge_changes,
    format_output_schema,
    normalize_judge_changes,
    unplanned_accepted_changes,
    unplanned_blocking_changes,
    validate_judge,
)
from runweld.engine.results import assignment_scope
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.structured import (
    dedupe_judge_changes as engine_dedupe_judge_changes,
    normalize_judge_changes as engine_normalize_judge_changes,
    unplanned_accepted_changes as engine_unplanned_accepted_changes,
    unplanned_blocking_changes as engine_unplanned_blocking_changes,
)
from runweld.factory.config import read_factory_config, write_factory_config
from runweld.state import db
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.ui.snapshot import build_global_snapshot
from runweld.workflow.judge import MAX_CONSECUTIVE_JUDGE_ROUNDS
from runweld.workflow.report import render_task_report
from cli_helpers import (
    complete_clarify,
    git_run,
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


def expect_validation_error(fn, substr: str) -> None:
    try:
        fn()
    except StructuredValidationError as exc:
        assert substr in str(exc), f"expected {substr!r} in {exc!s}"
    else:
        raise AssertionError(f"expected StructuredValidationError containing {substr!r}")


def setup_approved_task(repo: Path, sdir: Path, task_id: str, goal: str) -> tuple[Path, Path, object]:
    task = json.loads(
        run_cli(
            ["task", "start", task_id, "--goal", goal, "--profile", "codex", "--json"],
            cwd=repo,
            state_dir=sdir,
            check=True,
        ).stdout
    )
    tree = Path(task["worktree"])
    tdir = Path(task["task_dir"])
    complete_clarify(result=goal, cwd=tree, state_dir=sdir)
    run_cli(["prototype", "skip", "--by", "Oleg", "--words", "no proto"], cwd=tree, state_dir=sdir, check=True)
    (tdir / "plan.md").write_text(
        f"# Plan — {task_id}\n\n"
        "## Phases\n\n"
        "### Phase 1: Update greeting\n"
        "Territory: src/app.py\n"
        "Waits: none\n\n"
        "## Done\n\n"
        "1. `greet()` returns updated greeting — you check\n",
        encoding="utf-8",
    )
    (tdir / "summary.md").write_text("One phase updating src/app.py.\n", encoding="utf-8")
    write_run_contract(tdir, phase_checks={1: ["test -f src/app.py"]})
    run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
    satisfy_baseline(cwd=tree, state_dir=sdir)
    rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)["revision"]
    run_cli(
        ["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "approved"],
        cwd=tree,
        state_dir=sdir,
        check=True,
    )
    return tree, tdir, resolve_task_ref(cwd=tree, task_id=task_id)


async def _run_judge_changes() -> None:
    # ------------------------------------------------------------------
    # 1. Pure schema validation & helper contracts (`core/structured.py`)
    # ------------------------------------------------------------------
    assert engine_dedupe_judge_changes is dedupe_judge_changes
    assert engine_normalize_judge_changes is normalize_judge_changes
    assert engine_unplanned_blocking_changes is unplanned_blocking_changes
    assert engine_unplanned_accepted_changes is unplanned_accepted_changes

    schema_md = format_output_schema("judge", is_first=True, open_item_ids=[])
    assert '"changes"' in schema_md and "plan_ref" in schema_md and "unplanned_ok" in schema_md and "why" in schema_md
    assert "runweld cli" not in schema_md.lower() and "orchestrator" not in schema_md.lower()

    # Rejects missing or empty `changes` on `pass`
    expect_validation_error(
        lambda: validate_judge(
            {"verdict": "pass", "report": "ok", "predicted": "pass", "decisions": []},
            is_first=True,
            open_item_ids=[],
        ),
        "'changes'",
    )
    expect_validation_error(
        lambda: validate_judge(
            {"verdict": "pass", "report": "ok", "predicted": "pass", "decisions": [], "changes": []},
            is_first=True,
            open_item_ids=[],
        ),
        "'changes'",
    )

    # Rejects `unplanned_ok: true` without `why`
    expect_validation_error(
        lambda: validate_judge(
            {
                "verdict": "pass",
                "report": "ok",
                "predicted": "pass",
                "decisions": [],
                "changes": [{"behavior": "Adjusted log format", "plan_ref": None, "unplanned_ok": True}],
            },
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0].why",
    )
    expect_validation_error(
        lambda: validate_judge(
            {
                "verdict": "pass",
                "report": "ok",
                "predicted": "pass",
                "decisions": [],
                "changes": [{"behavior": "Adjusted log format", "plan_ref": "   ", "unplanned_ok": True, "why": "  "}],
            },
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0].why",
    )

    # Rejects non-bool `unplanned_ok` (even when plan_ref is provided!)
    for bad_bool in ("true", 1, 0, "false"):
        expect_validation_error(
            lambda b=bad_bool: validate_judge(
                {
                    "verdict": "pass",
                    "report": "ok",
                    "predicted": "pass",
                    "decisions": [],
                    "changes": [{"behavior": "Mapped change", "plan_ref": "Phase 1", "unplanned_ok": b}],
                },
                is_first=True,
                open_item_ids=[],
            ),
            "unplanned_ok must be a boolean",
        )

    # Rejects missing behavior, non-list changes, non-dict items, and non-string fields
    expect_validation_error(
        lambda: validate_judge(
            {
                "verdict": "pass",
                "report": "ok",
                "predicted": "pass",
                "decisions": [],
                "changes": [{"behavior": "   ", "plan_ref": "Phase 1"}],
            },
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0].behavior",
    )
    expect_validation_error(
        lambda: validate_judge(
            {"verdict": "pass", "report": "ok", "predicted": "pass", "decisions": [], "changes": "oops"},
            is_first=True,
            open_item_ids=[],
        ),
        "'changes' must be a list",
    )
    expect_validation_error(
        lambda: validate_judge(
            {"verdict": "pass", "report": "ok", "predicted": "pass", "decisions": [], "changes": [123]},
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0] must be an object",
    )
    expect_validation_error(
        lambda: validate_judge(
            {
                "verdict": "pass",
                "report": "ok",
                "predicted": "pass",
                "decisions": [],
                "changes": [{"behavior": 42, "plan_ref": "Phase 1"}],
            },
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0].behavior",
    )
    expect_validation_error(
        lambda: validate_judge(
            {
                "verdict": "pass",
                "report": "ok",
                "predicted": "pass",
                "decisions": [],
                "changes": [{"behavior": "x", "plan_ref": 99}],
            },
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0].plan_ref",
    )
    expect_validation_error(
        lambda: validate_judge(
            {
                "verdict": "pass",
                "report": "ok",
                "predicted": "pass",
                "decisions": [],
                "changes": [{"behavior": "x", "plan_ref": None, "why": 99}],
            },
            is_first=True,
            open_item_ids=[],
        ),
        "changes[0].why",
    )

    # Accepts mapped changes + justified unplanned_ok changes, deduplicates, normalizes whitespace, and strips stray pass notes/question
    valid_pass = validate_judge(
        {
            "verdict": "pass",
            "report": "All good",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "notes": [{"text": "Stray pass note", "cause": "bug"}],
            "question": "N/A",
            "changes": [
                {"behavior": "  Updated greet() return value  ", "plan_ref": "  Phase 1  ", "unplanned_ok": True},
                {"behavior": "Updated greet() return value", "plan_ref": "Phase 1"},
                {
                    "behavior": "  Added __all__ export  ",
                    "plan_ref": "   ",
                    "unplanned_ok": True,
                    "why": "  Avoids wildcard import leak  ",
                },
                {
                    "behavior": "Added __all__ export",
                    "plan_ref": None,
                    "unplanned_ok": True,
                    "why": "Avoids wildcard import leak",
                },
            ],
        },
        is_first=True,
        open_item_ids=[],
    )
    assert valid_pass["changes"] == [
        {"behavior": "Updated greet() return value", "plan_ref": "Phase 1", "unplanned_ok": False, "why": None},
        {
            "behavior": "Added __all__ export",
            "plan_ref": None,
            "unplanned_ok": True,
            "why": "Avoids wildcard import leak",
        },
    ], valid_pass["changes"]
    assert valid_pass["notes"] == [] and valid_pass["question"] is None, valid_pass
    assert unplanned_blocking_changes(valid_pass["changes"]) == []
    assert len(unplanned_accepted_changes(valid_pass["changes"])) == 1

    # `evidence-owed` does not require or return `changes`
    ev_owed = validate_judge(
        {"verdict": "evidence-owed", "report": "Missing review", "owed": "reviewer", "cases": []},
        is_first=True,
        open_item_ids=[],
    )
    assert ev_owed["verdict"] == "evidence-owed" and "changes" not in ev_owed

    # Accepts blocking unplanned change inside `validate_judge` so Layer 3 can mechanically downgrade without repair
    downgrade_candidate = validate_judge(
        {
            "verdict": "pass",
            "report": "Looks ok",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [
                {"behavior": "Updated greet()", "plan_ref": "Phase 1"},
                {"behavior": "Changed default port", "plan_ref": None, "unplanned_ok": False},
            ],
        },
        is_first=True,
        open_item_ids=[],
    )
    assert len(unplanned_blocking_changes(downgrade_candidate["changes"])) == 1
    assert unplanned_blocking_changes(downgrade_candidate["changes"])[0]["behavior"] == "Changed default port"

    # `round` and `question` allow omitted `changes` (defaulting to [])
    valid_round = validate_judge(
        {
            "verdict": "round",
            "report": "Needs fix",
            "predicted": "round",
            "decisions": [],
            "notes": [{"text": "Fix edge case", "cause": "bug"}],
        },
        is_first=True,
        open_item_ids=[],
    )
    assert valid_round["changes"] == []
    valid_question = validate_judge(
        {
            "verdict": "question",
            "report": "Unclear spec",
            "predicted": "pass",
            "decisions": [],
            "question": "Keep old default?",
        },
        is_first=True,
        open_item_ids=[],
    )
    assert valid_question["changes"] == []

    # ------------------------------------------------------------------
    # 2. Layer 2 CLI Guard (`--changes-json`, `bad-changes`, `unplanned-changes`)
    # ------------------------------------------------------------------
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td).resolve()
        sdir = init_state_env(tmp)
        repo = make_repo(tmp)
        onboard_repo(repo, state_dir=sdir)
        fref = db.get_factory("work")
        assert fref is not None

        run_cli(
            [
                "profile", "add", "codex",
                "--primary", "gpt-5", "--primary-provider", "codex",
                "--secondary", "gpt-5-mini", "--secondary-provider", "codex",
                "--json",
            ],
            cwd=repo,
            state_dir=sdir,
            check=True,
        )

        # CLI guard task
        tree_cli, tdir_cli, ref_cli = setup_approved_task(repo, sdir, "cli-guard", "Test CLI judge changes guard")
        (tree_cli / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree_cli)
        git_run(["commit", "-m", "feat: greet hello"], cwd=tree_cli)
        head_cli = git_run(["rev-parse", "HEAD"], cwd=tree_cli)
        with mutate_state(ref_cli) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_cli,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
        run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree_cli, state_dir=sdir, check=True)
        brief = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_cli, state_dir=sdir, check=True).stdout)
        run_cli(
            ["review", "complete", "--assignment", brief["assignment"], "--range", brief["range"]],
            cwd=tree_cli,
            state_dir=sdir,
            check=True,
        )

        # Malformed JSON -> bad-changes (no state mutation, no judge.md written)
        bad1 = run_cli(
            [
                "judge", "verdict", "pass", "--report", "Try", "--engine", "codex", "--predicted", "pass",
                "--changes-json", "{not-json",
            ],
            cwd=tree_cli,
            state_dir=sdir,
        )
        assert bad1.returncode != 0 and "bad-changes" in bad1.stderr, bad1.stderr
        assert not (tdir_cli / "judge.md").exists()

        # Non-list JSON -> bad-changes
        bad2 = run_cli(
            [
                "judge", "verdict", "pass", "--report", "Try", "--engine", "codex", "--predicted", "pass",
                "--changes-json", '{"behavior":"x"}',
            ],
            cwd=tree_cli,
            state_dir=sdir,
        )
        assert bad2.returncode != 0 and "bad-changes" in bad2.stderr, bad2.stderr

        # Invalid item (`unplanned_ok: true` without `why`) -> bad-changes
        bad3 = run_cli(
            [
                "judge", "verdict", "pass", "--report", "Try", "--engine", "codex", "--predicted", "pass",
                "--changes-json", json.dumps([{"behavior": "Extra toggle", "plan_ref": None, "unplanned_ok": True}]),
            ],
            cwd=tree_cli,
            state_dir=sdir,
        )
        assert bad3.returncode != 0 and "bad-changes" in bad3.stderr, bad3.stderr

        # Omitting `--changes-json` on normal CLI `judge verdict pass` MUST fail with `bad-changes`!
        bad_missing = run_cli(
            [
                "judge", "verdict", "pass", "--report", "Try omit changes", "--engine", "codex", "--predicted", "pass",
            ],
            cwd=tree_cli,
            state_dir=sdir,
        )
        assert bad_missing.returncode != 0 and "bad-changes" in bad_missing.stderr, bad_missing.stderr
        assert load_state(ref_cli)["judge"]["verdicts"] == []
        assert not (tdir_cli / "judge.md").exists()

        # Nonexistent / bogus `plan_ref` references MUST fail with `bad-changes`!
        for bogus_ref in ("Phase 99999", "P99", "Done #99", "fake-area#missing-rule", "Round 7", "Note #9", "trust me"):
            bad_ref = run_cli(
                [
                    "judge", "verdict", "pass", "--report", "Try bogus ref", "--engine", "codex", "--predicted", "pass",
                    "--changes-json", json.dumps([{"behavior": "Updated greet()", "plan_ref": bogus_ref}]),
                ],
                cwd=tree_cli,
                state_dir=sdir,
            )
            assert bad_ref.returncode != 0 and "bad-changes" in bad_ref.stderr, (bogus_ref, bad_ref.stderr)
            assert load_state(ref_cli)["judge"]["verdicts"] == []

        # Explicit `--changes-json '[]'` on CLI `judge verdict pass` -> bad-changes (no state mutation, no judge.md!)
        bad_empty = run_cli(
            [
                "judge", "verdict", "pass", "--report", "Try empty", "--engine", "codex", "--predicted", "pass",
                "--changes-json", "[]",
            ],
            cwd=tree_cli,
            state_dir=sdir,
        )
        assert bad_empty.returncode != 0 and "bad-changes" in bad_empty.stderr, bad_empty.stderr
        assert load_state(ref_cli)["judge"]["verdicts"] == []
        assert not (tdir_cli / "judge.md").exists()

        # Hard Layer 2 Guard: blocking unplanned change -> `unplanned-changes` (no state mutation, no judge.md!)
        blocked_json = json.dumps([
            {"behavior": "Updated greet()", "plan_ref": "Phase 1"},
            {"behavior": "Switched CLI exit code", "plan_ref": None, "unplanned_ok": False},
        ])
        refused = run_cli(
            [
                "judge", "verdict", "pass", "--report", "Try pass", "--engine", "codex", "--predicted", "pass",
                "--changes-json", blocked_json,
            ],
            cwd=tree_cli,
            state_dir=sdir,
        )
        assert refused.returncode != 0 and "unplanned-changes" in refused.stderr, refused.stderr
        assert "Switched CLI exit code" in refused.stderr, refused.stderr
        assert load_state(ref_cli)["judge"]["verdicts"] == []
        assert not (tdir_cli / "judge.md").exists()

        # CLI `--changes-json` works on `question` (non-empty) and `round` (`[]` and non-empty), persisting `changes`
        q_res = json.loads(
            run_cli(
                [
                    "judge", "verdict", "question", "--report", "Need answer", "--question", "Keep greeting?",
                    "--engine", "codex", "--predicted", "pass",
                    "--changes-json", json.dumps([{"behavior": "Updated greet()", "plan_ref": "Phase 1"}]),
                    "--json",
                ],
                cwd=tree_cli,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        assert len(q_res["changes"]) == 1 and q_res["changes"][0]["plan_ref"] == "Phase 1"
        run_cli(["judge", "answer", "--text", "Yes, keep it"], cwd=tree_cli, state_dir=sdir, check=True)
        r_res = json.loads(
            run_cli(
                [
                    "judge", "verdict", "round", "--report", "Note unplanned",
                    "--note", "Remove extra toggle", "off-plan",
                    "--changes-json", blocked_json, "--json",
                ],
                cwd=tree_cli,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        assert len(r_res["changes"]) == 2
        r_empty = json.loads(
            run_cli(
                [
                    "judge", "verdict", "round", "--report", "Empty changes list allowed on round",
                    "--note", "Minor fix", "bug", "--changes-json", "[]", "--json",
                ],
                cwd=tree_cli,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        assert r_empty["changes"] == []

        # `judge verdict pass` with mapped + justified `unplanned_ok` (plus duplicates) succeeds and persists deduplicated `changes`
        accepted_json = json.dumps([
            {"behavior": "Updated greet() to return 'hello'", "plan_ref": "Phase 1"},
            {"behavior": "  Updated greet() to return 'hello'  ", "plan_ref": "Phase 1"},
            {"behavior": "Trimmed trailing blank line", "plan_ref": None, "unplanned_ok": True, "why": "Matches formatter rule"},
        ])
        ok_pass = json.loads(
            run_cli(
                [
                    "judge", "verdict", "pass", "--report", "Looks solid", "--retro", "no",
                    "--changes-json", accepted_json, "--json",
                ],
                cwd=tree_cli,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        assert len(ok_pass["changes"]) == 2
        st_cli = load_state(ref_cli)
        assert st_cli["judge"]["verdicts"][-1]["changes"] == [
            {"behavior": "Updated greet() to return 'hello'", "plan_ref": "Phase 1", "unplanned_ok": False, "why": None},
            {"behavior": "Trimmed trailing blank line", "plan_ref": None, "unplanned_ok": True, "why": "Matches formatter rule"},
        ]

        # Verify `render_task_report` renders Changes cleanly, tolerates legacy verdicts, and omits dangling header for empty-behavior items
        rep_md = render_task_report(ref_cli, st_cli)
        assert "**Changes:**" in rep_md
        assert "Updated greet() to return 'hello' — `Phase 1`" in rep_md
        assert "Trimmed trailing blank line — `unplanned-ok` (Matches formatter rule)" in rep_md
        legacy_st = json.loads(json.dumps(st_cli))
        for v in legacy_st["judge"]["verdicts"]:
            v.pop("changes", None)
        assert "**Changes:**" not in render_task_report(ref_cli, legacy_st)
        malformed_st = json.loads(json.dumps(legacy_st))
        malformed_st["judge"]["verdicts"][-1]["changes"] = [{"behavior": "   ", "plan_ref": "Phase 1"}, "not-a-dict"]
        assert "**Changes:**" not in render_task_report(ref_cli, malformed_st)

        # ------------------------------------------------------------------
        # 3. Engine Layer 3 Mechanical Downgrade (`pass` -> `round` with `off-plan` note)
        # ------------------------------------------------------------------
        bins = tmp / "bins"
        bins.mkdir()

        # 3a. With max_auto_rounds=1: cycle 1 pass w/ blocking unplanned change -> downgraded to round -> R1 -> cycle 2 clean pass -> human-gate!
        fcfg = read_factory_config(fref)
        fcfg["pipeline"] = {"max_auto_rounds": 1}
        write_factory_config(fref, fcfg)

        _, _, ref_dg = setup_approved_task(repo, sdir, "mech-downgrade", "Test mechanical pass->round downgrade")
        dg_codex = write_exec(
            bins / "fake-codex-downgrade",
            '''
import json, os, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1])
cwd = Path(os.getcwd())
tdir = Path(os.environ["RUNWELD_TASK_PATH"])

if "failed validation" in prompt:
    raise RuntimeError("mechanical downgrade must NOT trigger a judge validation repair turn!")

if "# Implementer Brief" in prompt:
    (cwd / "src" / "app.py").write_text("def greet():\\n    return 'hello'\\n\\nEXTRA = 1\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=cwd, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "feat: greet + extra"], cwd=cwd, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
    payload = {"status": "done", "became": "Updated greet() and added EXTRA", "commits": [sha], "checks": {"test -f src/app.py": "passed"}}
elif "# Round " in prompt:
    assert "Unplanned behavior change outside plan/spec: Added unplanned EXTRA constant" in prompt, prompt
    (cwd / "src" / "app.py").write_text("def greet():\\n    return 'hello'\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=cwd, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "fix: remove unplanned EXTRA"], cwd=cwd, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
    payload = {"status": "done", "became": "Removed unplanned EXTRA constant", "commits": [sha], "note_sources": {}}
elif "# Reviewer Brief" in prompt:
    rctr = tdir / ".rcount"
    rn = int(rctr.read_text()) + 1 if rctr.is_file() else 1
    rctr.write_text(str(rn))
    cov = [{"req": "done:1", "status": "verified", "evidence": "Checked src/app.py"}]
    if rn == 1:
        payload = {
            "summary": "Minor observation noted.",
            "findings": [
                {"kind": "observation", "text": "Consider a docstring on greet()", "where": "src/app.py:1", "source": None, "again": None}
            ],
            "coverage": cov,
        }
    else:
        payload = {"summary": "Clean review", "findings": [], "coverage": cov}
elif "# Judge Brief" in prompt:
    ctr = tdir / ".jcount"
    n = int(ctr.read_text()) + 1 if ctr.is_file() else 1
    ctr.write_text(str(n))
    if n == 1:
        payload = {
            "verdict": "pass",
            "report": "Checks passed.",
            "predicted": "pass",
            "retro": "no",
            "decisions": [{"id": "O1", "action": "let-through", "reason": "Non-blocking observation"}],
            "notes": [{"text": "Stray pass note should be discarded", "cause": "bug"}],
            "question": "N/A",
            "changes": [
                {"behavior": "Updated greet() to return 'hello'", "plan_ref": "Phase 1"},
                {"behavior": "Added unplanned EXTRA constant", "plan_ref": None, "unplanned_ok": False},
            ],
        }
    else:
        payload = {
            "verdict": "pass",
            "report": "Unplanned change removed; all mapped.",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [
                {"behavior": "Updated greet() to return 'hello'", "plan_ref": "Phase 1"},
            ],
        }
elif "# Land Brief" in prompt:
    payload = {
        "guide": "# Review Guide\\n\\nVerified greet() update.\\n",
        "merge_message": None,
        "history_note": "Retained initial commit and unplanned-change cleanup commit.",
    }
else:
    raise RuntimeError(f"Unexpected prompt: {prompt[:160]}")

reply = "```json\\n" + json.dumps(payload) + "\\n```"
print(json.dumps({"type": "thread.started", "thread_id": "t-dg"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)
out_file.write_text(reply, encoding="utf-8")
''',
        )
        orch_dg = TaskOrchestrator(binary_overrides={"codex": str(dg_codex)})
        res_dg = await orch_dg.drive_task(ref_dg)
        assert res_dg["ok"] and res_dg["stage"] == "human-gate", res_dg
        st_dg = load_state(ref_dg)
        verdicts_dg = st_dg["judge"]["verdicts"]
        assert len(verdicts_dg) == 2, verdicts_dg
        assert verdicts_dg[0]["kind"] == "round", verdicts_dg[0]
        assert "Mechanically downgraded from pass to round due to 1 unplanned behavior change(s)." in verdicts_dg[0]["report"]
        assert verdicts_dg[0]["question"] is None, "stray pass question must not leak into downgraded round"
        assert st_dg["judge"]["pending_question"] is None, "stray pass question must not deadlock with pending_question"
        assert verdicts_dg[0]["decisions"] == [
            {"id": "O1", "action": "let-through", "reason": "Non-blocking observation"}
        ], verdicts_dg[0]["decisions"]
        assert len(verdicts_dg[0]["changes"]) == 2
        assert len(st_dg["notes"]) == 1, f"stray pass notes must not be recorded: {st_dg['notes']}"
        assert st_dg["notes"][0]["cause"] == "off-plan"
        assert st_dg["notes"][0]["author"] == "judge"
        assert "Added unplanned EXTRA constant" in st_dg["notes"][0]["text"]
        assert len(st_dg["rounds"]) == 1 and st_dg["rounds"][0]["kind"] == "judge"
        assert verdicts_dg[1]["kind"] == "pass"
        assert len(verdicts_dg[1]["changes"]) == 1

        # ------------------------------------------------------------------
        # 4. `unplanned_ok: true` with `why`: lands + surfaces in `guide.md` + `ui/snapshot.py`
        # ------------------------------------------------------------------
        tree_ok, tdir_ok, ref_ok = setup_approved_task(repo, sdir, "unplanned-ok", "Test unplanned_ok surfacing")
        ok_codex = write_exec(
            bins / "fake-codex-unplanned-ok",
            '''
import json, os, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1])
cwd = Path(os.getcwd())

if "# Implementer Brief" in prompt:
    (cwd / "src" / "app.py").write_text("def greet():\\n    return 'hello'\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=cwd, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "feat: greet hello"], cwd=cwd, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
    payload = {"status": "done", "became": "Updated greet()", "commits": [sha], "checks": {"test -f src/app.py": "passed"}}
elif "# Reviewer Brief" in prompt:
    payload = {"summary": "Clean review", "findings": [], "coverage": [{"req": "done:1", "status": "verified", "evidence": "Checked src/app.py"}]}
elif "# Judge Brief" in prompt:
    payload = {
        "verdict": "pass",
        "report": "All good with one benign incidental fix.",
        "predicted": "pass",
        "retro": "no",
        "decisions": [],
        "changes": [
            {"behavior": "Updated greet() to return 'hello'", "plan_ref": "Phase 1"},
            {
                "behavior": "Normalized trailing newline in src/app.py",
                "plan_ref": None,
                "unplanned_ok": True,
                "why": "Required to keep linter formatting clean",
            },
        ],
    }
elif "# Land Brief" in prompt:
    payload = {"guide": "# Human Review Guide\\n\\nCheck greet() output.\\n", "merge_message": None}
else:
    raise RuntimeError(f"Unexpected prompt: {prompt[:160]}")

reply = "```json\\n" + json.dumps(payload) + "\\n```"
print(json.dumps({"type": "thread.started", "thread_id": "t-ok"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)
out_file.write_text(reply, encoding="utf-8")
''',
        )
        orch_ok = TaskOrchestrator(binary_overrides={"codex": str(ok_codex)})
        res_ok = await orch_ok.drive_task(ref_ok)
        assert res_ok["ok"] and res_ok["stage"] == "human-gate", res_ok
        guide_ok = (tdir_ok / "guide.md").read_text(encoding="utf-8")
        assert "## Unplanned changes noted by Judge" in guide_ok, guide_ok
        assert "Normalized trailing newline in src/app.py" in guide_ok, guide_ok
        assert "Required to keep linter formatting clean" in guide_ok, guide_ok
        assert "Updated greet() to return 'hello'" not in guide_ok, "mapped changes must not clutter unplanned section"

        # Idempotent re-write of guide.md must not duplicate the unplanned section
        run_cli(
            ["human-gate", "page", "write", "--guide-file", str(tdir_ok / "guide.md")],
            cwd=tree_ok,
            state_dir=sdir,
            check=True,
        )
        guide_ok_again = (tdir_ok / "guide.md").read_text(encoding="utf-8")
        assert guide_ok_again.count("## Unplanned changes noted by Judge") == 1, guide_ok_again

        # Verify `ui/snapshot.py` exposes `changes` cleanly (and tolerates legacy verdicts with no `changes`)
        with mutate_state(ref_cli) as st_leg:
            for v in st_leg["judge"]["verdicts"]:
                v.pop("changes", None)
        snap, _etag = build_global_snapshot()
        tasks_by_id = {t["id"]: t for p in snap["projects"] for t in p["tasks"]}
        ok_snap_v = tasks_by_id["unplanned-ok"]["judge"]["latest_verdict"]
        assert len(ok_snap_v["changes"]) == 2, ok_snap_v
        assert ok_snap_v["changes"][1]["unplanned_ok"] is True
        assert ok_snap_v["changes"][1]["why"] == "Required to keep linter formatting clean"
        leg_snap_v = tasks_by_id["cli-guard"]["judge"]["latest_verdict"]
        assert leg_snap_v["changes"] == [], leg_snap_v

        # ------------------------------------------------------------------
        # 5. Mechanical downgrade capped at `max_auto_rounds=0` + manual override preserves BOTH
        #    `unplanned_ok: true` AND blocking unplanned changes with deferral context in `guide.md` + `ui/snapshot.py`
        # ------------------------------------------------------------------
        fcfg["pipeline"] = {"max_auto_rounds": 0}
        write_factory_config(fref, fcfg)

        tree_ov, tdir_ov, ref_ov = setup_approved_task(repo, sdir, "cap-override", "Test cap + manual override")
        ov_codex = write_exec(
            bins / "fake-codex-override",
            '''
import json, os, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1])
cwd = Path(os.getcwd())

if "# Implementer Brief" in prompt:
    (cwd / "src" / "app.py").write_text("def greet():\\n    return 'hello'\\n\\nDEBUG = True\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=cwd, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "feat: greet + debug"], cwd=cwd, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
    payload = {"status": "done", "became": "Updated greet() + debug flag", "commits": [sha], "checks": {"test -f src/app.py": "passed"}}
elif "# Reviewer Brief" in prompt:
    payload = {"summary": "Clean review", "findings": [], "coverage": [{"req": "done:1", "status": "verified", "evidence": "Checked src/app.py"}]}
elif "# Judge Brief" in prompt:
    payload = {
        "verdict": "pass",
        "report": "Checks green.",
        "predicted": "pass",
        "retro": "no",
        "decisions": [],
        "changes": [
            {"behavior": "Updated greet() to return 'hello'", "plan_ref": "Phase 1"},
            {"behavior": "Added type hint on greet()", "plan_ref": None, "unplanned_ok": True, "why": "Clarifies signature"},
            {"behavior": "Exported extra DEBUG flag", "plan_ref": None, "unplanned_ok": False, "why": "Added for local debugging"},
        ],
    }
elif "# Land Brief" in prompt:
    payload = {"guide": "# Override Review Guide\\n\\nManual review after override.\\n", "merge_message": None}
else:
    raise RuntimeError(f"Unexpected prompt: {prompt[:160]}")

reply = "```json\\n" + json.dumps(payload) + "\\n```"
print(json.dumps({"type": "thread.started", "thread_id": "t-ov"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)
out_file.write_text(reply, encoding="utf-8")
''',
        )
        orch_ov = TaskOrchestrator(binary_overrides={"codex": str(ov_codex)})
        r_cap = await orch_ov.drive_task(ref_ov)
        assert r_cap["ok"] and r_cap["outcome"] == "waiting_human" and r_cap["stage"] == "judge", r_cap
        st_ov = load_state(ref_ov)
        assert st_ov["build_blocker"] and st_ov["build_blocker"]["reason"] == "max_auto_rounds"
        assert st_ov["judge"]["verdicts"][-1]["kind"] == "round"
        assert st_ov["notes"][0]["cause"] == "off-plan"

        # Human overrides via `judge verdict pass` (omitting --changes-json) -> inherits all judged changes + preserves blocking in round_override
        run_cli(
            ["judge", "verdict", "pass", "--report", "Human accepts extra DEBUG flag for inspection"],
            cwd=tree_ov,
            state_dir=sdir,
            check=True,
        )
        st_ov_after = load_state(ref_ov)
        assert st_ov_after["build_blocker"] is None
        ov_verdict = st_ov_after["judge"]["verdicts"][-1]
        assert ov_verdict["kind"] == "pass"
        assert len(ov_verdict["changes"]) == 3, ov_verdict["changes"]
        assert len(ov_verdict["round_override"]["unplanned_changes"]) == 1
        assert ov_verdict["round_override"]["unplanned_changes"][0]["behavior"] == "Exported extra DEBUG flag"
        assert st_ov_after["notes"][0]["status"] == "superseded"

        # Drive through landing -> guide.md MUST surface Deferred feedback + BOTH unplanned_ok AND blocking with deferral context + judge note!
        r_land = await orch_ov.drive_task(ref_ov)
        assert r_land["ok"] and r_land["stage"] == "human-gate", r_land
        guide_ov = (tdir_ov / "guide.md").read_text(encoding="utf-8")
        assert "## Deferred judge feedback" in guide_ov, guide_ov
        assert "## Unplanned changes noted by Judge" in guide_ov, guide_ov
        assert "- Added type hint on greet() — Clarifies signature" in guide_ov, guide_ov
        assert (
            "- Exported extra DEBUG flag — deferred by human override: Human accepts extra DEBUG flag for inspection (judge note: Added for local debugging)"
            in guide_ov
        ), guide_ov
        assert guide_ov.count("Added type hint on greet()") == 1, guide_ov
        assert guide_ov.count("Exported extra DEBUG flag") == 2, (
            f"expected 1 in Deferred note + 1 in Unplanned section:\n{guide_ov}"
        )

        snap_ov, _ = build_global_snapshot()
        ov_snap_task = next(t for p in snap_ov["projects"] for t in p["tasks"] if t["id"] == "cap-override")
        assert len(ov_snap_task["judge"]["latest_verdict"]["changes"]) == 3

        # Also test explicit `--changes-json` during `round_override` still merges `unplanned_ok: true` from overridden verdict (deduplicated)
        tree_ove, _, ref_ove = setup_approved_task(
            repo, sdir, "cap-override-explicit", "Test explicit changes-json on round override"
        )
        (tree_ove / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree_ove)
        git_run(["commit", "-m", "feat: greet"], cwd=tree_ove)
        head_ove = git_run(["rev-parse", "HEAD"], cwd=tree_ove)
        with mutate_state(ref_ove) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_ove,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
        run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree_ove, state_dir=sdir, check=True)
        b_ove = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_ove, state_dir=sdir, check=True).stdout)
        run_cli(
            ["review", "complete", "--assignment", b_ove["assignment"], "--range", b_ove["range"]],
            cwd=tree_ove,
            state_dir=sdir,
            check=True,
        )
        run_cli(
            [
                "judge", "verdict", "round", "--report", "Downgraded", "--engine", "codex", "--predicted", "pass",
                "--note", "Unplanned change", "off-plan",
                "--changes-json", json.dumps([
                    {"behavior": "Updated greet()", "plan_ref": "Phase 1"},
                    {"behavior": "Kept compat alias", "plan_ref": None, "unplanned_ok": True, "why": "Avoids breaking callers"},
                    {"behavior": "Changed banner text", "plan_ref": None, "unplanned_ok": False},
                ]),
            ],
            cwd=tree_ove,
            state_dir=sdir,
            check=True,
        )
        TaskOrchestrator()._record_blocker(
            ref_ove,
            stage="judge",
            subkey="judge-c1",
            parsed={"reason": "max_auto_rounds", "verdict_index": 0, "question": "Override?"},
        )
        ov_exp = json.loads(
            run_cli(
                [
                    "judge", "verdict", "pass", "--report", "Manual override with explicit changes",
                    "--changes-json", json.dumps([{"behavior": "Updated greet()", "plan_ref": "Phase 1"}]),
                    "--json",
                ],
                cwd=tree_ove,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        assert [c["behavior"] for c in ov_exp["changes"]] == ["Updated greet()", "Kept compat alias"], ov_exp["changes"]
        assert [c["behavior"] for c in ov_exp["round_override"]["unplanned_changes"]] == ["Changed banner text"]

        # ------------------------------------------------------------------
        # 6. `MAX_CONSECUTIVE_JUDGE_ROUNDS` (`stopped=True`) triggered by mechanically downgraded verdict
        # ------------------------------------------------------------------
        tree_st, tdir_st, ref_st = setup_approved_task(
            repo, sdir, "cap-stopped", "Test stopped consecutive judge rounds on downgrade"
        )
        (tree_st / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree_st)
        git_run(["commit", "-m", "feat: greet stopped"], cwd=tree_st)
        head_st = git_run(["rev-parse", "HEAD"], cwd=tree_st)
        with mutate_state(ref_st) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_st,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
            st["judge"]["judge_rounds_streak"] = MAX_CONSECUTIVE_JUDGE_ROUNDS
        run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree_st, state_dir=sdir, check=True)
        b_st = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_st, state_dir=sdir, check=True).stdout)
        run_cli(
            ["review", "complete", "--assignment", b_st["assignment"], "--range", b_st["range"]],
            cwd=tree_st,
            state_dir=sdir,
            check=True,
        )

        st_codex = write_exec(
            bins / "fake-codex-stopped",
            '''
import json, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1])

if "# Judge Brief" in prompt:
    payload = {
        "verdict": "pass",
        "report": "Checks green on final streak attempt.",
        "predicted": "pass",
        "retro": "no",
        "decisions": [],
        "changes": [
            {"behavior": "Updated greet()", "plan_ref": "Phase 1"},
            {"behavior": "Added harmless comment", "plan_ref": None, "unplanned_ok": True, "why": "Clarifies intent"},
            {"behavior": "Unplanned telemetry ping", "plan_ref": None, "unplanned_ok": False, "why": "Diagnostics"},
        ],
    }
elif "# Land Brief" in prompt:
    payload = {"guide": "# Stopped Escalation Guide\\n\\nInspect stopped verdict.\\n", "merge_message": None}
else:
    raise RuntimeError(f"Unexpected prompt: {prompt[:160]}")

reply = "```json\\n" + json.dumps(payload) + "\\n```"
print(json.dumps({"type": "thread.started", "thread_id": "t-st"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)
out_file.write_text(reply, encoding="utf-8")
''',
        )
        orch_st = TaskOrchestrator(binary_overrides={"codex": str(st_codex)})
        res_st = await orch_st.drive_task(ref_st)
        assert res_st["ok"] and res_st["stage"] == "human-gate", res_st
        st_stopped = load_state(ref_st)
        last_st_v = st_stopped["judge"]["verdicts"][-1]
        assert last_st_v["kind"] == "round" and last_st_v["stopped"] is True
        assert f"exceeded cap of {MAX_CONSECUTIVE_JUDGE_ROUNDS} consecutive judge rounds" in last_st_v["stop_reason"]
        guide_st = (tdir_st / "guide.md").read_text(encoding="utf-8")
        assert "## Unplanned changes noted by Judge" in guide_st, guide_st
        assert "- Added harmless comment — Clarifies intent" in guide_st, guide_st
        assert (
            f"- Unplanned telemetry ping — exceeded cap of {MAX_CONSECUTIVE_JUDGE_ROUNDS} consecutive judge rounds (judge note: Diagnostics)"
            in guide_st
        ), guide_st

        # ------------------------------------------------------------------
        # 7. Crash recovery on a mechanically downgraded judge attempt (`status='done'`, `applied_at IS NULL`)
        #    + defense-in-depth against raw saved stray `question`/`notes` on a `pass` verdict
        # ------------------------------------------------------------------
        tree_rec, _, ref_rec = setup_approved_task(
            repo, sdir, "crash-recover", "Test crash recovery of downgraded judge attempt"
        )
        (tree_rec / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree_rec)
        git_run(["commit", "-m", "feat: greet recover"], cwd=tree_rec)
        head_rec = git_run(["rev-parse", "HEAD"], cwd=tree_rec)
        with mutate_state(ref_rec) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_rec,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
        run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree_rec, state_dir=sdir, check=True)
        b_rec = json.loads(run_cli(["review", "brief", "--json"], cwd=tree_rec, state_dir=sdir, check=True).stdout)
        run_cli(
            ["review", "complete", "--assignment", b_rec["assignment"], "--range", b_rec["range"]],
            cwd=tree_rec,
            state_dir=sdir,
            check=True,
        )

        st_rec_pre = load_state(ref_rec)
        rec_scope = assignment_scope(ref_rec, st_rec_pre, "judge", "judge-c1")
        saved_att = db.insert_attempt(
            ref_rec.pk,
            stage="judge",
            subkey="judge-c1",
            role="judge",
            provider="codex",
            model="gpt-5",
            effort="",
            assignment={
                "version": 11,
                "schema": "judge",
                "subkey": "judge-c1",
                "scope": rec_scope,
                "before_head": head_rec,
            },
        )
        db.finish_attempt(
            saved_att["id"],
            status="done",
            result_head=head_rec,
            result_json={
                "verdict": "pass",
                "report": "Recovered pass payload with unplanned change.",
                "predicted": "pass",
                "retro": "no",
                "decisions": [],
                "notes": [{"text": "Legacy stray note", "cause": "bug"}],
                "question": "Legacy N/A",
                "changes": [
                    {"behavior": "Updated greet()", "plan_ref": "Phase 1"},
                    {"behavior": "Recovered unplanned toggle", "plan_ref": None, "unplanned_ok": False},
                ],
            },
        )

        fail_if_called_codex = write_exec(
            bins / "fake-codex-no-judge",
            '''
import sys
if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)
raise RuntimeError("Judge worker must NOT be re-invoked when recovering an unapplied done attempt!")
''',
        )
        orch_rec = TaskOrchestrator(binary_overrides={"codex": str(fail_if_called_codex)})
        rec_outcome = await orch_rec._drive_judge_step(ref_rec, load_state(ref_rec), asyncio.Event())
        assert rec_outcome == "waiting_human", rec_outcome
        st_rec_post = load_state(ref_rec)
        assert len(st_rec_post["judge"]["verdicts"]) == 1
        rec_v = st_rec_post["judge"]["verdicts"][0]
        assert rec_v["kind"] == "round"
        assert "Mechanically downgraded from pass to round due to 1 unplanned behavior change(s)." in rec_v["report"]
        assert st_rec_post["judge"]["pending_question"] is None, "saved stray question must not set pending_question"
        assert len(st_rec_post["notes"]) == 1 and st_rec_post["notes"][0]["cause"] == "off-plan"
        assert "Recovered unplanned toggle" in st_rec_post["notes"][0]["text"]
        assert st_rec_post["build_blocker"] and st_rec_post["build_blocker"]["reason"] == "max_auto_rounds"
        att_after = [a for a in db.list_attempts(ref_rec.pk) if a["role"] == "judge"]
        assert len(att_after) == 1 and att_after[0]["applied_at"] is not None, att_after

        # ------------------------------------------------------------------
        # 7. Regression: Judge bad plan_ref auto-repairs, AND Reviewer/Judge
        #    run with full diagnostic access (untracked fixture OK) while
        #    modifying tracked repo files is rejected cleanly!
        # ------------------------------------------------------------------
        tree_imp, _, ref_imp = setup_approved_task(
            repo, sdir, "guard-mut", "Verify judge ref repair & tracked immutability"
        )
        (tree_imp / "src" / "app.py").write_text("def greet():\n    return 'guarded'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree_imp)
        git_run(["commit", "-m", "feat: guarded greet"], cwd=tree_imp)
        head_imp = git_run(["rev-parse", "HEAD"], cwd=tree_imp)
        with mutate_state(ref_imp) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_imp,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
        run_cli(["review", "checks", "record", "--cmd", "true", "--exit", "0"], cwd=tree_imp, state_dir=sdir, check=True)

        fake_codex_guard = write_exec(
            bins / "fake-codex-guard",
            r'''
import json, os, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None
sandbox = args[args.index("-s") + 1] if "-s" in args else ""
if not sandbox:
    for idx, tok in enumerate(args):
        if tok == "-c" and idx + 1 < len(args) and args[idx + 1].startswith("sandbox_mode="):
            sandbox = args[idx + 1].split("=", 1)[1].strip('"')
            break
prompt = sys.stdin.read()
cwd = Path.cwd()
tdir = Path(os.environ["RUNWELD_TASK_PATH"])

def emit(obj, sid):
    text = "```json\n" + json.dumps(obj) + "\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)

assert sandbox == "workspace-write", f"expected workspace-write, got {sandbox!r}"
if "Reviewer Brief" in prompt or (tdir / ".in-reviewer-repair").is_file():
    if not (tdir / ".rev-mutated-once").is_file():
        (tdir / ".rev-mutated-once").write_text("1", encoding="utf-8")
        (tdir / ".in-reviewer-repair").write_text("1", encoding="utf-8")
        # Turn 1: reviewer illegally edits a tracked repo file -> MUST be rejected by post_check!
        (cwd / "src" / "app.py").write_text("def greet():\n    return 'hijacked'\n", encoding="utf-8")
        emit({"summary": "Clean review", "findings": [], "coverage": [{"req": "done:1", "status": "verified", "evidence": "Checked"}]}, sid="01rev000-0000-7000-8000-000000000001")
    else:
        (tdir / ".in-reviewer-repair").unlink(missing_ok=True)
        # Turn 2 (repair): restore tracked file, create an untracked diagnostic fixture -> MUST SUCCEED!
        subprocess.run(["git", "checkout", "--", "src/app.py"], cwd=cwd, check=True)
        (cwd / ".diag-fixture.tmp").write_text("diagnostic ok\n", encoding="utf-8")
        emit({"summary": "Clean review after restoring tracked file", "findings": [], "coverage": [{"req": "done:1", "status": "verified", "evidence": "Checked"}]}, sid="01rev000-0000-7000-8000-000000000002")
elif "Judge Brief" in prompt or "nonexistent Phase 99999" in prompt or "failed validation" in prompt:
    if not (tdir / ".judge-badref-once").is_file():
        (tdir / ".judge-badref-once").write_text("1", encoding="utf-8")
        # Turn 1: judge cites nonexistent Phase 99999 -> MUST be rejected by post_check & repaired!
        emit({
            "verdict": "pass",
            "report": "Looks good",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [{"behavior": "Updated greet()", "plan_ref": "Phase 99999"}],
        }, sid="01jdg000-0000-7000-8000-000000000001")
    else:
        # Turn 2 (repair): judge also creates an untracked diagnostic file and cites valid Phase 1 / Done #1 -> PASSES!
        (cwd / ".judge-diag.tmp").write_text("checked\n", encoding="utf-8")
        emit({
            "verdict": "pass",
            "report": "All changes verified against Phase 1 and Done #1.",
            "predicted": "pass",
            "retro": "no",
            "decisions": [],
            "changes": [{"behavior": "Updated greet()", "plan_ref": "Phase 1 / Done #1"}],
        }, sid="01jdg000-0000-7000-8000-000000000002")
else:
    raise RuntimeError(f"Unexpected prompt: {prompt[:160]}")
''',
        )
        orch_guard = TaskOrchestrator(binary_overrides={"codex": str(fake_codex_guard)})
        rev_step = await orch_guard._drive_review_step(ref_imp, load_state(ref_imp), asyncio.Event())
        assert rev_step == "continue", rev_step
        rev_atts = [a for a in db.list_attempts(ref_imp.pk) if a["role"] == "reviewer"]
        assert [a["status"] for a in rev_atts] == ["failed", "done"], rev_atts
        assert "must not modify tracked repository files" in (rev_atts[0].get("error") or ""), rev_atts[0]
        assert (tree_imp / ".diag-fixture.tmp").is_file(), "untracked diagnostic file must be allowed"
        # Clean untracked files before land backup (which requires clean tree), keeping judge test focused
        (tree_imp / ".diag-fixture.tmp").unlink()

        with mutate_state(ref_imp) as st:
            st["stage"] = "judge"
        # Judge turn 1 cites Phase 99999 -> fails post_check; repair turn 2 cites Phase 1 / Done #1 -> passes!
        try:
            await orch_guard._drive_judge_step(ref_imp, load_state(ref_imp), asyncio.Event())
        except Exception:
            pass
        jdg_atts = [a for a in db.list_attempts(ref_imp.pk) if a["role"] == "judge"]
        assert len(jdg_atts) == 2 and [a["status"] for a in jdg_atts] == ["failed", "done"], jdg_atts
        assert "Phase 99999" in (jdg_atts[0].get("error") or ""), jdg_atts[0]
        assert jdg_atts[1]["applied_at"] is not None, jdg_atts[1]
        assert (tree_imp / ".judge-diag.tmp").is_file()

        # ------------------------------------------------------------------
        # 8. Regression: Phase A1 required checks (creating ignored __pycache__/)
        #    run BEFORE Phase A2 full-access Reviewer (untracked fixture + tracked repair)
        #    with zero dirty-tree/check-input-changed collision; and a failing
        #    required check (exit 1) still lets Reviewer run before Fix 1 batches both.
        # ------------------------------------------------------------------
        tree_ser, tdir_ser, ref_ser = setup_approved_task(
            repo, sdir, "review-serial", "Verify checks serialize before full-access reviewer",
        )
        (tree_ser / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (tree_ser / "src" / "app.py").write_text("def greet():\n    return 'serial'\n", encoding="utf-8")
        git_run(["add", ".gitignore", "src/app.py"], cwd=tree_ser)
        git_run(["commit", "-m", "feat: serial review fixture"], cwd=tree_ser)
        head_ser = git_run(["rev-parse", "HEAD"], cwd=tree_ser)
        order_log = tdir_ser / ".phase-a-order"
        ser_check_cmd = (
            f"mkdir -p src/__pycache__ && printf 'bc' > src/__pycache__/app.cpython-314.pyc && "
            f"printf 'check\\n' >> {shlex.quote(str(order_log))}"
        )
        with mutate_state(ref_ser) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": [ser_check_cmd], "required": [ser_check_cmd]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_ser,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]

        fake_codex_serial = write_exec(
            bins / "fake-codex-serial",
            r'''
import json, os, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None
prompt = sys.stdin.read()
cwd = Path.cwd()
tdir = Path(os.environ["RUNWELD_TASK_PATH"])
order_log = tdir / ".phase-a-order"

def emit(obj, sid):
    text = "```json\n" + json.dumps(obj) + "\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)

assert (cwd / "src" / "__pycache__" / "app.cpython-314.pyc").is_file(), "check must complete before reviewer starts"
if not (tdir / ".rev-turn1-done").is_file():
    (tdir / ".rev-turn1-done").write_text("1", encoding="utf-8")
    with order_log.open("a", encoding="utf-8") as fh:
        fh.write("reviewer-t1\n")
    (cwd / "src" / "app.py").write_text("def greet():\n    return 'mutated'\n", encoding="utf-8")
    emit({"summary": "Clean review", "findings": [], "coverage": [{"req": "done:1", "status": "verified", "evidence": "Checked"}]}, sid="01ser000-0000-7000-8000-000000000001")
else:
    with order_log.open("a", encoding="utf-8") as fh:
        fh.write("reviewer-t2\n")
    subprocess.run(["git", "checkout", "--", "src/app.py"], cwd=cwd, check=True)
    (cwd / ".diag-fixture.tmp").write_text("diagnostic ok\n", encoding="utf-8")
    emit({"summary": "Clean review after restoring tracked file", "findings": [], "coverage": [{"req": "done:1", "status": "verified", "evidence": "Checked"}]}, sid="01ser000-0000-7000-8000-000000000002")
''',
        )
        orch_ser = TaskOrchestrator(binary_overrides={"codex": str(fake_codex_serial)})
        ok_lease, _ = db.acquire_task_lease(ref_ser.pk, owner_pid=os.getpid(), worktree_path=str(tree_ser))
        assert ok_lease
        try:
            # Step 1: Phase A1 runs checks only.
            step1 = await orch_ser._drive_review_step(ref_ser, load_state(ref_ser), asyncio.Event())
            assert step1 == "continue", step1
            st_ser1 = load_state(ref_ser)
            assert len(st_ser1["review"]["cycles"][0]["checks"]) == 1, st_ser1["review"]["cycles"][0]["checks"]
            assert st_ser1["review"]["cycles"][0]["checks"][0]["exit_code"] == 0
            assert st_ser1["review"]["cycles"][0]["reviews"] == [], "reviewer must not run in Phase A1"
            assert [a["role"] for a in db.list_attempts(ref_ser.pk)] == ["checks"]

            # Step 2: Phase A2 runs full-access Reviewer (turn 1 tracked edit rejected -> turn 2 repair + untracked fixture).
            step2 = await orch_ser._drive_review_step(ref_ser, load_state(ref_ser), asyncio.Event())
            assert step2 == "continue", step2
            st_ser2 = load_state(ref_ser)
            assert len(st_ser2["review"]["cycles"][0]["reviews"]) == 1, st_ser2["review"]["cycles"][0]["reviews"]
            assert (tree_ser / ".diag-fixture.tmp").is_file()
            assert order_log.read_text(encoding="utf-8").splitlines() == ["check", "reviewer-t1", "reviewer-t2"]
            all_ser_atts = db.list_attempts(ref_ser.pk)
            assert [a["role"] for a in all_ser_atts] == ["checks", "reviewer", "reviewer"], all_ser_atts
            assert all(
                "dirty-tree" not in (a.get("error") or "") and "check-input-changed" not in (a.get("error") or "")
                for a in all_ser_atts
            ), all_ser_atts
        finally:
            db.release_task_lease(ref_ser.pk, owner_pid=os.getpid())

        # 8b. A required check exiting 1 is recorded cleanly, Reviewer still runs next tick,
        #     and Fix 1 batches BOTH the failed check and the reviewer defect together.
        tree_bf, _, ref_bf = setup_approved_task(
            repo, sdir, "review-batch-fix", "Verify failing check + reviewer defect batch into Fix 1",
        )
        (tree_bf / "src" / "app.py").write_text("def greet():\n    return 'broken'\n", encoding="utf-8")
        git_run(["add", "src/app.py"], cwd=tree_bf)
        git_run(["commit", "-m", "feat: failing check fixture"], cwd=tree_bf)
        head_bf = git_run(["rev-parse", "HEAD"], cwd=tree_bf)
        fail_cmd = "echo failing check >&2; exit 1"
        with mutate_state(ref_bf) as st:
            st["stage"] = "review"
            st["run"]["checks"] = {"full": [fail_cmd], "required": [fail_cmd]}
            st["review"]["cycles"] = [{
                "id": 1, "round": None, "head": head_bf,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]

        fake_codex_defect = write_exec(
            bins / "fake-codex-defect",
            r'''
import json, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None
_ = sys.stdin.read()
payload = {
    "summary": "Found one defect.",
    "findings": [
        {
            "kind": "defect",
            "text": "greet() returns broken greeting",
            "where": "src/app.py:2",
            "source": None,
            "again": None,
        }
    ],
    "coverage": [{"req": "done:1", "status": "verified", "evidence": "Inspected src/app.py:2"}],
}
text = "```json\n" + json.dumps(payload) + "\n```"
if out_file:
    out_file.write_text(text, encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "01def000-0000-7000-8000-000000000001"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)
''',
        )
        orch_bf = TaskOrchestrator(binary_overrides={"codex": str(fake_codex_defect)})
        ok_lease, _ = db.acquire_task_lease(ref_bf.pk, owner_pid=os.getpid(), worktree_path=str(tree_bf))
        assert ok_lease
        try:
            # Tick 1: failing required check executes and records exit_code=1.
            bf_step1 = await orch_bf._drive_review_step(ref_bf, load_state(ref_bf), asyncio.Event())
            assert bf_step1 == "continue", bf_step1
            st_bf1 = load_state(ref_bf)
            assert len(st_bf1["review"]["cycles"][0]["checks"]) == 1
            assert st_bf1["review"]["cycles"][0]["checks"][0]["exit_code"] == 1
            assert st_bf1["review"]["cycles"][0]["reviews"] == []
            assert st_bf1["review"]["cycles"][0]["fixes"] == []

            # Tick 2: Reviewer still runs despite the failed required check.
            bf_step2 = await orch_bf._drive_review_step(ref_bf, load_state(ref_bf), asyncio.Event())
            assert bf_step2 == "continue", bf_step2
            st_bf2 = load_state(ref_bf)
            assert len(st_bf2["review"]["cycles"][0]["reviews"]) == 1
            assert len(st_bf2["review"]["cycles"][0]["findings"]) == 1
            assert st_bf2["review"]["cycles"][0]["fixes"] == []

            # Tick 3: Fix 1 opens with BOTH the failed check and the reviewer defect batched together.
            bf_step3 = await orch_bf._drive_review_step(ref_bf, load_state(ref_bf), asyncio.Event())
            assert bf_step3 == "continue", bf_step3
            st_bf3 = load_state(ref_bf)
            fixes_bf = st_bf3["review"]["cycles"][0]["fixes"]
            assert len(fixes_bf) == 1 and fixes_bf[0]["status"] == "open", fixes_bf
            assert {item["kind"] for item in fixes_bf[0]["items"]} == {"check", "defect"}, fixes_bf[0]["items"]
        finally:
            db.release_task_lease(ref_bf.pk, owner_pid=os.getpid())


class TestRunweldJudgeChanges(unittest.TestCase):
    def test_judge_changes_contracts_and_workflow(self) -> None:
        asyncio.run(_run_judge_changes())


if __name__ == "__main__":
    unittest.main()
