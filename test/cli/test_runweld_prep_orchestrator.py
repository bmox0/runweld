"""Tests for reactive preparation orchestrator, scouts, prototyper, plan import, and Iron Gate #1."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runweld.core.machine import question_text
from runweld.core.structured import (
    MAX_SCOUTS_PER_BATCH,
    PLANNER_ACTIONS,
    PROTOTYPER_KINDS,
    SCHEMA_KINDS,
    StructuredValidationError,
    format_output_schema,
    validate_planner_turn,
    validate_prototyper,
    validate_scout,
)
from runweld.engine import herdr as rw_herdr
from runweld.engine import structured as engine_structured
from runweld.engine.attempts import _worktree_git_writable_dirs
from runweld.engine.handoff import render_durable_handoff_markdown
from runweld.engine.results import assignment_scope
from runweld.engine.runner import (
    MAX_PROTOTYPE_SPAWNS_PER_TURN,
    MAX_SCOUT_ROUNDS_PER_TURN,
    TaskOrchestrator,
)
from runweld.engine.sessions import prior_session, save_session_record, session_record
from runweld.engine.stages.drafting import DraftingStageMixin
from runweld.engine.supervisor import _UNSTARTED_DISPATCH, run_supervised
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha
from runweld.runners import RunRequest
from runweld.state import db
from runweld.state.store import load_state, mutate_state
from runweld.ui.evidence import BRIEF_STAGES
from runweld.ui.snapshot import build_global_snapshot
from runweld.workflow.spec_plan import plan_readiness
from v9_helpers import REPO_ROOT, complete_clarify, git_run, init_state_env, make_repo, onboard_repo, run_cli


def assert_raises_validation(fn, expected_substr: str = ""):
    try:
        fn()
    except StructuredValidationError as exc:
        if expected_substr:
            assert expected_substr in str(exc), f"expected {expected_substr!r} in {exc!r}"
        return
    raise AssertionError(f"expected StructuredValidationError ({expected_substr!r})")


def write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


FAKE_PREP_CODEX = r'''
from v9_helpers import write_run_contract
import json, os, re, sys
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
is_resume = "resume" in args
resumed_sid = args[args.index("--") + 1] if (is_resume and "--" in args) else ""
prompt = sys.stdin.read()
tdir = Path(os.environ["RUNWELD_TASK_PATH"])
tid = os.environ.get("RUNWELD_TASK_ID", "")
log_file = tdir / ".fake-codex-calls.jsonl"

def emit(obj, sid):
    text = "```json\n" + json.dumps(obj) + "\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 20}}), flush=True)

role = "unknown"
if "# Scout Brief" in prompt:
    role = "scout"
elif "# Prototyper Brief" in prompt:
    role = "prototyper"
elif "# Planner Session" in prompt or "failed validation" in prompt:
    role = "planner"

with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "role": role,
        "sandbox": sandbox,
        "is_resume": is_resume,
        "resumed_sid": resumed_sid,
        "ephemeral": "--ephemeral" in args,
        "prompt_head": prompt[:180],
    }) + "\n")

if role == "scout":
    assert sandbox == "danger-full-access", f"Scout should run with full execution access, got {sandbox!r}"
    assert "--ephemeral" in args, "Scout must be cold/ephemeral"
    assert not is_resume, "Scout must never resume a prior session"
    m_lbl = re.search(r"# Scout Brief — Task `[^`]+` · ([a-z0-9-]+)", prompt)
    lbl = m_lbl.group(1) if m_lbl else "area"
    if tid == "partial-scout" and lbl == "fail-scout" and not (tdir / ".fail-scout-once").is_file():
        (tdir / ".fail-scout-once").write_text("1", encoding="utf-8")
        print("simulated transient scout crash", file=sys.stderr)
        sys.exit(2)
    secret_tag = f" token={os.environ['RUNWELD_TEST_SECRET_TOKEN']}" if tid == "redact-prep" and "RUNWELD_TEST_SECRET_TOKEN" in os.environ else ""
    emit({
        "summary": f"Inspected {lbl} cleanly.{secret_tag}",
        "findings": [f"Found existing module for {lbl} in src/app.py:1{secret_tag}"],
        "files": ["src/app.py"],
        "risks": [f"Watch edge cases in {lbl}{secret_tag}"],
    }, sid=f"01scout00-0000-7000-8000-0000000000{os.getpid() % 90 + 10}")

elif role == "prototyper":
    assert not is_resume, "Prototyper must start cold"
    art_dir = tdir / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    if "failed validation" in prompt or (tdir / ".proto-tried-escape").is_file():
        (art_dir / "preview.html").write_text("<!doctype html><h1>Markdown Preview</h1>\n", encoding="utf-8")
        emit({
            "summary": "Created safe Markdown preview prototype.",
            "artifact": "preview.html",
            "notes": ["Uses clean single-column layout"],
        }, sid="01proto00-0000-7000-8000-000000000002")
    else:
        # First prototyper attempt tries path traversal outside artifacts/ -> MUST be rejected by post_check!
        (tdir / ".proto-tried-escape").write_text("1", encoding="utf-8")
        (tdir / "escape.html").write_text("should not be accepted\n", encoding="utf-8")
        emit({
            "summary": "Attempted escape path.",
            "artifact": "../escape.html",
            "notes": [],
        }, sid="01proto00-0000-7000-8000-000000000001")

elif tid == "prep-e2e":
    state_file = tdir / ".planner-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    planner_sid = "01plan000-0000-7000-8000-000000000001"
    if step == 1:
        assert not is_resume, "First planner turn starts a fresh hot session"
        assert "--ephemeral" not in args, "Planner session must persist"
        emit({
            "reply": "Dispatching two parallel scouts before asking questions.",
            "action": "spawn_scouts",
            "scouts": [
                {"label": "Code Layout", "focus": "Source files", "prompt": "Map src/ structure"},
                {"label": "Test Setup", "focus": "Tests", "prompt": "Inspect test setup"},
            ],
        }, sid=planner_sid)
    elif step == 2:
        assert is_resume and resumed_sid == planner_sid, f"Step 2 must resume hot planner session: {is_resume} {resumed_sid}"
        assert "Inspected code-layout cleanly." in prompt and "Inspected test-setup cleanly." in prompt, prompt
        emit({
            "reply": "Scouts finished. Please confirm output format.",
            "action": "ask_human",
            "questions": [
                {
                    "question": "Which output format should the renderer emit?",
                    "context": "Scouts found src/app.py has no existing renderer.",
                    "options": ["Markdown only", "Markdown + HTML"],
                }
            ],
            "settled": "Codebase layout verified via scouts",
        }, sid=planner_sid)
    elif step == 3:
        assert is_resume and resumed_sid == planner_sid, f"Step 3 must resume hot planner session after human reply: {is_resume} {resumed_sid}"
        assert "Use Markdown only" in prompt, prompt
        emit({
            "reply": "Got it (Markdown only). Building a quick preview artifact.",
            "action": "spawn_prototyper",
            "prototyper": {
                "brief": "Render a static HTML preview showing the Markdown output layout.",
                "kind": "ui",
                "artifact_name": "preview.html",
            },
        }, sid=planner_sid)
    elif step == 4:
        assert is_resume and resumed_sid == planner_sid, f"Step 4 must resume hot planner session after prototyper: {is_resume} {resumed_sid}"
        assert "preview.html" in prompt, prompt
        (tdir / "spec.md").write_text(
            "# Markdown Export Spec\n\n## Why\nExport notes cleanly as Markdown.\n\n## Spec\n"
            "+ export#markdown\nAbout: Markdown export\nEmit Markdown output only.\n"
            "Why: Human requested Markdown only.\nDone: Export produces valid Markdown.\n",
            encoding="utf-8",
        )
        (tdir / "plan.md").write_text(
            "# Markdown Export Plan\n\n## Phases\n\n"
            "### Phase 1: Renderer\nTerritory: src/render.py\nWaits: none\n\n"
            "Implement Markdown renderer.\n\n"
            "## Done\n\n1. Renderer emits Markdown — you check\n",
            encoding="utf-8",
        )
        write_run_contract(tdir, phase_checks={1: ["test -f src/render.py"]})
        (tdir / "summary.md").write_text("Single-phase Markdown renderer with spec.\n", encoding="utf-8")
        emit({
            "reply": "Drafted spec.md, plan.md, and summary.md for Iron Gate #1.",
            "action": "ready_for_plan_gate",
            "settled": "Markdown only; preview verified",
        }, sid=planner_sid)
    else:
        raise RuntimeError(f"Unexpected planner step {step}")

elif tid == "scout-cap":
    state_file = tdir / ".cap-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01cap0000-0000-7000-8000-000000000001"
    if step <= 3:
        emit({
            "reply": f"Requesting scout round {step}.",
            "action": "spawn_scouts",
            "scouts": [{"label": f"round-{step}", "focus": "Code", "prompt": "Check code"}],
        }, sid=sid)
    else:
        assert "Scout reconnaissance is complete" in prompt, prompt
        emit({
            "reply": "Proceeding to ask human after scout cap.",
            "action": "ask_human",
            "questions": ["Ready to proceed?"],
        }, sid=sid)

elif tid == "proto-cap":
    state_file = tdir / ".pcap-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01pcap000-0000-7000-8000-000000000001"
    if step <= 2:
        emit({
            "reply": f"Requesting prototyper #{step}.",
            "action": "spawn_prototyper",
            "prototyper": {"brief": "Preview", "kind": "ui", "artifact_name": "preview.html"},
        }, sid=sid)
    else:
        assert "Prototype generation is complete" in prompt, prompt
        emit({
            "reply": "Proceeding to ask human after prototyper cap.",
            "action": "ask_human",
            "questions": ["Approve preview?"],
        }, sid=sid)

elif tid == "bug-guard":
    # Always tries to jump to plan gate without repro_command or red-test artifact!
    emit({
        "reply": "Skipping reproduction and jumping straight to plan.",
        "action": "ready_for_plan_gate",
    }, sid="01bug0000-0000-7000-8000-000000000001")

elif tid == "clarify-then-plan":
    state_file = tdir / ".ctp-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01ctp0000-0000-7000-8000-000000000001"
    if step == 1:
        assert not is_resume
        emit({
            "reply": "Scope is clear; advancing to plan drafting.",
            "action": "ready_for_plan_gate",
            "settled": "Scope clear without extra questions",
        }, sid=sid)
    elif step == 2:
        assert is_resume and resumed_sid == sid, f"Plan drafting must resume hot planner session: {is_resume} {resumed_sid}"
        (tdir / "plan.md").write_text(
            "# Direct Plan\n\n## Phases\n\n"
            "### Phase 1: Impl\nTerritory: src/app.py\nWaits: none\n\nUpdate app.\n\n"
            "## Done\n\n1. App works — you check\n",
            encoding="utf-8",
        )
        write_run_contract(tdir, phase_checks={1: ["test -f src/app.py"]})
        (tdir / "summary.md").write_text("Single-phase direct plan.\n", encoding="utf-8")
        emit({
            "reply": "Drafted plan.md and summary.md.",
            "action": "ready_for_plan_gate",
            "no_spec_changes": True,
            "settled": "Internal tweak only",
        }, sid=sid)
    else:
        raise RuntimeError(f"Unexpected clarify-then-plan step {step}")

elif tid == "partial-scout":
    state_file = tdir / ".ps-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01ps00000-0000-7000-8000-000000000001"
    if step == 1:
        emit({
            "reply": "Spawning two scouts where one fails transiently.",
            "action": "spawn_scouts",
            "scouts": [
                {"label": "ok-scout", "focus": "Core", "prompt": "Check core"},
                {"label": "fail-scout", "focus": "Edge", "prompt": "Check edge"},
            ],
        }, sid=sid)
    else:
        assert "Inspected ok-scout cleanly." in prompt, prompt
        emit({
            "reply": "Recovered after partial scout failure.",
            "action": "ask_human",
            "questions": ["Proceed after retry?"],
        }, sid=sid)

elif tid in ("recover-scout", "recover-proto"):
    sid = "01rec0000-0000-7000-8000-000000000001"
    if tid == "recover-scout":
        assert "Recovered scout findings from crash" in prompt, prompt
    else:
        assert "Recovered prototype preview" in prompt, prompt
    emit({
        "reply": f"Resumed cleanly after {tid} recovery.",
        "action": "ask_human",
        "questions": ["Looks good?"],
    }, sid=sid)

elif tid == "idempotent-msg":
    state_file = tdir / ".idem-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01idem000-0000-7000-8000-000000000001"
    if step == 1:
        emit({
            "reply": "First question.",
            "action": "ask_human",
            "questions": ["First choice?"],
        }, sid=sid)
    elif step == 2:
        assert "First answer" in prompt, prompt
        emit({
            "reply": "Follow-up question after first answer.",
            "action": "ask_human",
            "questions": ["Second choice?"],
        }, sid=sid)
    else:
        raise RuntimeError(f"Idempotent retry should NOT invoke Planner step {step}!")

elif tid == "tmpl-plan":
    emit({
        "reply": "Have a question before editing plan.md.",
        "action": "ask_human",
        "questions": ["Target platform?"],
    }, sid="01tmpl000-0000-7000-8000-000000000001")

elif tid == "unanswered-q":
    # Tries to jump to ready_for_plan_gate even though clarify has unanswered open questions!
    emit({
        "reply": "Jumping ahead despite open questions.",
        "action": "ready_for_plan_gate",
    }, sid="01unans00-0000-7000-8000-000000000001")

elif tid == "redact-prep":
    state_file = tdir / ".red-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01red0000-0000-7000-8000-000000000001"
    sec = os.environ.get("RUNWELD_TEST_SECRET_TOKEN", "SUPERSECRET999")
    if step == 1:
        emit({
            "reply": "Scouting for secret test.",
            "action": "spawn_scouts",
            "scouts": [{"label": "sec", "focus": f"Check {sec}", "prompt": "Scan"}],
        }, sid=sid)
    else:
        emit({
            "reply": f"Found secret {sec} in logs.",
            "action": "ask_human",
            "questions": [
                {"question": f"Rotate {sec}?", "context": f"Context {sec}", "options": [f"Keep {sec}", "Rotate"]}
            ],
        }, sid=sid)

elif tid == "sup-prep":
    state_file = tdir / ".sup-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01sup0000-0000-7000-8000-000000000001"
    if step == 1:
        emit({
            "reply": "Supervised prep asking a question.",
            "action": "ask_human",
            "questions": ["Confirm supervised mode?"],
        }, sid=sid)
    else:
        assert "Confirmed supervised" in prompt, prompt
        emit({
            "reply": "Received supervised confirmation.",
            "action": "ask_human",
            "questions": [],
            "settled": "Confirmed supervised",
        }, sid=sid)

elif tid in ("imp-ok", "stale-scout"):
    assert "external plan" in prompt.lower() and "valid-plan.md" in prompt, prompt[:400]
    assert (tdir / "imported" / "plan.md").is_file(), "staged imported/plan.md must exist"
    # Plan is already Runweld-compliant: keep it 1:1 and draft concise summary.md
    write_run_contract(tdir, phase_checks={1: ["test -f src/core.py"], 2: ["test -f tests/test_core.py"]})
    (tdir / "summary.md").write_text("Reviewed 2-phase imported plan ready for Iron Gate #1.\n", encoding="utf-8")
    emit({
        "reply": "Verified imported Runweld plan and drafted summary.md.",
        "action": "ready_for_plan_gate",
        "no_spec_changes": True,
    }, sid=f"01imp0000-0000-7000-8000-0000000000{11 if tid == 'imp-ok' else 12}")

elif tid == "imp-freeform":
    assert "external plan" in prompt.lower() and "Free-form Design Notes" in prompt, prompt[:600]
    (tdir / "plan.md").write_text(
        "# Adapted Freeform Feature\n\n## Phases\n\n"
        "### Phase 1: Core API\nTerritory: src/api.py\nWaits: none\n\nBuild the endpoint described in the notes.\n\n"
        "## Done\n\n1. Endpoint responds with 200 — you check\n",
        encoding="utf-8",
    )
    write_run_contract(tdir, phase_checks={1: ["test -f src/api.py"]})
    (tdir / "summary.md").write_text("Adapted free-form notes into a 1-phase Runweld plan.\n", encoding="utf-8")
    emit({
        "reply": "Adapted free-form external plan into Runweld plan.md and summary.md.",
        "action": "ready_for_plan_gate",
        "no_spec_changes": True,
    }, sid="01impff00-0000-7000-8000-000000000001")

elif tid == "plan-open-q":
    state_file = tdir / ".poq-step"
    step = int(state_file.read_text()) if state_file.is_file() else 0
    step += 1
    state_file.write_text(str(step))
    sid = "01poq0000-0000-7000-8000-000000000001"
    if step == 1:
        (tdir / "plan.md").write_text(
            "# Retry Policy Plan\n\n## Phases\n\n"
            "### Phase 1: Retries\nTerritory: src/retry.py\nWaits: none\n\nAdd retry helper.\n\n"
            "## Done\n\n1. Retries succeed — you check\n",
            encoding="utf-8",
        )
        write_run_contract(tdir, phase_checks={1: ["test -f src/retry.py"]})
        (tdir / "summary.md").write_text("Single-phase retry helper.\n", encoding="utf-8")
        emit({
            "reply": "Drafted initial retry plan.",
            "action": "ready_for_plan_gate",
            "no_spec_changes": True,
        }, sid=sid)
    elif step == 2:
        assert "Wait, check retries" in prompt, prompt
        emit({
            "reply": "Before we approve, let's confirm backoff strategy.",
            "action": "ask_human",
            "questions": [
                {
                    "question": "Should retries use exponential backoff?",
                    "context": "Fixed delay vs exponential backoff affects timeouts.",
                    "options": ["Exponential backoff", "Fixed 1s delay"],
                }
            ],
        }, sid=sid)
    elif step == 3:
        assert "Exponential backoff" in prompt, prompt
        (tdir / "plan.md").write_text(
            "# Retry Policy Plan (Exponential)\n\n## Phases\n\n"
            "### Phase 1: Exponential Retries\nTerritory: src/retry.py\nWaits: none\n\nAdd exponential backoff retry helper.\n\n"
            "## Done\n\n1. Exponential retries succeed — you check\n",
            encoding="utf-8",
        )
        (tdir / "summary.md").write_text("Single-phase exponential backoff retry helper.\n", encoding="utf-8")
        emit({
            "reply": "Updated plan with exponential backoff. Ready for Iron Gate #1.",
            "action": "ready_for_plan_gate",
            "no_spec_changes": True,
        }, sid=sid)
    else:
        raise RuntimeError(f"Unexpected plan-open-q step {step}")

else:
    raise RuntimeError(f"Unhandled task {tid!r} prompt: {prompt[:200]}")
'''


async def run_all() -> None:
    old_hc_bin = os.environ.get("RUNWELD_HC_BIN")
    try:
        with tempfile.TemporaryDirectory(prefix="runweld-prep-orch-") as td:
            tmp = Path(td).resolve()
            sdir = init_state_env(tmp)
            repo = make_repo(tmp, "demo")
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "app.py").write_text("APP = True\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=repo)
            git_run(["commit", "-m", "feat: add app"], cwd=repo)
            onboard_repo(repo, state_dir=sdir)
            project = db.get_project_by_key("work", "demo")

            fake_codex = write_exec(
                tmp / "fake-codex",
                f"import sys\nsys.path.insert(0, {str(REPO_ROOT / 'test/cli')!r})\n" + FAKE_PREP_CODEX,
            )
            fake_hc = str(REPO_ROOT / "test" / "cli" / "fake_hc.py")
            os.environ["RUNWELD_HC_BIN"] = fake_hc

            orch = TaskOrchestrator(binary_overrides={"codex": str(fake_codex)})

            # Verify strict artifact traversal & symlink rejection directly (C3)
            art_test_dir = tmp / "art-check"
            (art_test_dir / "artifacts").mkdir(parents=True)
            outside = art_test_dir / "outside.html"
            outside.write_text("secret", encoding="utf-8")
            outside_dir = tmp / "outside-dir"
            outside_dir.mkdir()
            (outside_dir / "escaped.html").write_text("escaped", encoding="utf-8")
            safe = art_test_dir / "artifacts" / "good.html"
            safe.write_text("ok", encoding="utf-8")
            (art_test_dir / "artifacts" / "nested").mkdir()
            nested_safe = art_test_dir / "artifacts" / "nested" / "ok.html"
            nested_safe.write_text("ok", encoding="utf-8")
            sym = art_test_dir / "artifacts" / "sym.html"
            sym.symlink_to(outside)
            sym_sub = art_test_dir / "artifacts" / "sublink"
            sym_sub.symlink_to(outside_dir)

            res_ok, err_ok = DraftingStageMixin._resolve_strict_artifact_path(art_test_dir, "good.html")
            assert res_ok == safe.resolve() and err_ok is None, (res_ok, err_ok)
            res_rel, err_rel = DraftingStageMixin._resolve_strict_artifact_path(art_test_dir, "artifacts/good.html")
            assert res_rel == safe.resolve() and err_rel is None, (res_rel, err_rel)
            res_nest, err_nest = DraftingStageMixin._resolve_strict_artifact_path(art_test_dir, "nested/ok.html")
            assert res_nest == nested_safe.resolve() and err_nest is None, (res_nest, err_nest)
            res_abs, err_abs = DraftingStageMixin._resolve_strict_artifact_path(
                art_test_dir, str(art_test_dir / "artifacts" / "good.html")
            )
            assert res_abs == safe.resolve() and err_abs is None, (res_abs, err_abs)
            for bad_path in (
                "../outside.html",
                "artifacts/../outside.html",
                str(outside),
                "sym.html",
                "sublink/escaped.html",
                "missing.html",
                ".",
                "artifacts",
            ):
                res_bad, err_bad = DraftingStageMixin._resolve_strict_artifact_path(art_test_dir, bad_path)
                assert res_bad is None and err_bad, f"expected rejection for {bad_path!r}, got {(res_bad, err_bad)}"

            # Symlinked `<task_dir>/artifacts` directory MUST be rejected!
            sym_art_tdir = tmp / "sym-art-tdir"
            sym_art_tdir.mkdir()
            (sym_art_tdir / "artifacts").symlink_to(outside_dir)
            res_sa, err_sa = DraftingStageMixin._resolve_strict_artifact_path(sym_art_tdir, "escaped.html")
            assert res_sa is None and "symlink" in (err_sa or ""), (res_sa, err_sa)

            # Symlinked `<task_dir>` itself MUST be rejected!
            sym_tdir = tmp / "sym-tdir-link"
            sym_tdir.symlink_to(art_test_dir)
            res_st, err_st = DraftingStageMixin._resolve_strict_artifact_path(sym_tdir, "good.html")
            assert res_st is None and "symlink" in (err_st or ""), (res_st, err_st)

            # =====================================================================
            # 2. Full reactive hot Planner flow:
            #    plain run (0 attempts) -> run --prep (2 parallel RO scouts -> hot resume -> structured ask_human)
            #    -> run --message (clear & archive Q&A -> hot resume -> prototyper traversal reject + repair
            #    -> hot resume -> spec+plan+summary -> Iron Gate #1) -> plan approve clears planner session!
            # =====================================================================
            run_cli(["task", "start", "prep-e2e", "--goal", "Add Markdown export", "--json"], cwd=repo, state_dir=sdir, check=True)
            tref, _ = db.get_task(project.id, "prep-e2e")
            tdir = tref.task_dir

            # Plain run on clarify MUST NOT launch any LLM
            plain = await orch.drive_task(tref)
            assert plain["ok"] and plain["outcome"] == "waiting_human" and plain["stage"] == "clarify", plain
            assert db.list_attempts(tref.pk) == [], "plain drive_task on clarify must make 0 attempts"

            # Verify `next --json` surfaces `--prep` and `plan import` options
            nxt0 = json.loads(run_cli(["next", "prep-e2e", "--json"], cwd=tref.worktree, state_dir=sdir, check=True).stdout)
            cmds0 = [a.get("command") or "" for a in nxt0["actions"]]
            assert any("--prep" in c for c in cmds0), cmds0
            assert any("plan import" in c for c in cmds0), cmds0

            # Step A: `run --prep` -> 2 parallel RO scouts -> hot Planner resume -> structured ask_human
            r1 = await orch.drive_task(tref, prep=True)
            assert r1["ok"] and r1["outcome"] == "waiting_human" and r1["stage"] == "clarify", r1
            assert r1["questions"] == ["Which output format should the renderer emit?"], r1
            assert r1["question_items"][0]["options"] == ["Markdown only", "Markdown + HTML"], r1["question_items"]
            assert len(r1.get("scout_reports") or []) == 2, r1
            assert (tdir / "briefs" / "scout-code-layout.md").is_file()
            assert (tdir / "briefs" / "scout-test-setup.md").is_file()

            # Verify both scouts ran nested under root task terminal in fake_hc and timeline emitted scout.finished
            timeline_lines = [
                json.loads(line)
                for line in (tdir / "logs" / "orchestrator.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            scout_events = [ev for ev in timeline_lines if ev.get("kind") == "scout.finished"]
            assert len(scout_events) == 2, scout_events

            # Verify structured question persisted in SQLite
            st_after_r1 = load_state(tref)
            open_qs = st_after_r1["discovery"]["clarify"]["questions"]
            assert len(open_qs) == 1 and isinstance(open_qs[0], dict), open_qs
            assert open_qs[0]["question"] == "Which output format should the renderer emit?"
            assert open_qs[0]["options"] == ["Markdown only", "Markdown + HTML"]

            # Verify every scout attempt was nested under root terminal (reservation has parent) and applied_at is set
            atts_r1 = db.list_attempts(tref.pk)
            scout_atts = [a for a in atts_r1 if a["role"] == "scout"]
            assert len(scout_atts) == 2 and all(a["applied_at"] for a in scout_atts), scout_atts
            for sa in scout_atts:
                resv = json.loads(
                    (tdir / "logs" / f"attempt-{sa['id']}.worker" / "reservation.json").read_text(encoding="utf-8")
                )
                assert resv.get("parent"), f"Scout attempt #{sa['id']} must nest under task root terminal: {resv}"

            # Step B: Human replies via `run --message "Use Markdown only"`
            r2 = await orch.drive_task(tref, message="Use Markdown only")
            assert r2["ok"] and r2["outcome"] == "waiting_human" and r2["stage"] == "plan", r2
            assert r2["ready_for_approval"] is True and r2.get("revision"), r2
            assert r2.get("prototype_artifact") and Path(r2["prototype_artifact"]).name == "preview.html", r2

            # Verify verbatim human answer archived with preserved context/options
            st_after_r2 = load_state(tref)
            qa = st_after_r2["discovery"]["clarify"]["qa"]
            assert (
                len(qa) == 1
                and qa[0]["answer"] == "Use Markdown only"
                and qa[0]["options"] == ["Markdown only", "Markdown + HTML"]
            ), qa
            # Verify prototype artifact recorded under artifacts/ (and escape attempt was rejected!)
            proto_art = Path(st_after_r2["discovery"]["prototype"]["artifact"]).resolve()
            assert proto_art == (tdir / "artifacts" / "preview.html").resolve() and proto_art.is_file()
            proto_atts = [a for a in db.list_attempts(tref.pk) if a["role"] == "prototyper"]
            assert [a["status"] for a in proto_atts] == ["failed", "done"], proto_atts
            assert "escapes" in (proto_atts[0].get("error") or ""), proto_atts[0]

            # Verify Planner reused the EXACT SAME hot session across turns 2, 3, and 4!
            calls = [
                json.loads(ln)
                for ln in (tdir / ".fake-codex-calls.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            planner_calls = [c for c in calls if c["role"] == "planner"]
            assert len(planner_calls) == 4, planner_calls
            assert planner_calls[0]["is_resume"] is False
            assert all(
                c["is_resume"] is True and c["resumed_sid"] == "01plan000-0000-7000-8000-000000000001"
                for c in planner_calls[1:]
            ), planner_calls

            # Verify Iron Gate #1 parked (NOT self-approved!) and `plan approve` clears planner session and opens `build`!
            assert st_after_r2["stage"] == "plan" and st_after_r2["plan"]["approved"] is None
            planner_add_dirs = list(
                dict.fromkeys([
                    str(tref.task_dir),
                    str(tref.project.factory.root),
                    *_worktree_git_writable_dirs(tref.worktree),
                ])
            )
            req_check = RunRequest(
                prompt="Check", cwd=tref.worktree, model="gpt-5", full_access=True, add_dirs=planner_add_dirs,
            )
            rec_before, assign_before, rep_before = session_record(
                st_after_r2, req_check, stage="plan", subkey="prep-plan-99", role="planner", binary=str(fake_codex)
            )
            assert (
                prior_session(
                    tref,
                    req_check,
                    rec_before,
                    provider="codex",
                    stage="plan",
                    role="planner",
                    assignment=assign_before,
                    repair=rep_before,
                    repair_session=None,
                )
                == "01plan000-0000-7000-8000-000000000001"
            ), "hot Planner session should still be valid before plan approve"

            rev = r2["revision"]
            ap = json.loads(
                run_cli(
                    ["plan", "approve", "prep-e2e", "--revision", rev, "--by", "Oleg", "--words", "ship plan", "--json"],
                    cwd=tref.worktree,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert ap["stage"] == "build", ap
            st_approved = load_state(tref)
            assert st_approved["planner_session"]["session_id"] == ""
            rec_after, assign_after, rep_after = session_record(
                st_approved, req_check, stage="plan", subkey="prep-plan-99", role="planner", binary=str(fake_codex)
            )
            assert (
                prior_session(
                    tref,
                    req_check,
                    rec_after,
                    provider="codex",
                    stage="plan",
                    role="planner",
                    assignment=assign_after,
                    repair=rep_after,
                    repair_session=None,
                )
                is None
            ), "plan approve must invalidate hot Planner session"

            # =====================================================================
            # 3. Safety bounds: MAX_SCOUT_ROUNDS_PER_TURN, MAX_PROTOTYPE_SPAWNS_PER_TURN, bug guard
            # =====================================================================
            assert MAX_SCOUT_ROUNDS_PER_TURN == 2
            assert MAX_PROTOTYPE_SPAWNS_PER_TURN == 1

            # 3a. Scout round cap
            run_cli(["task", "start", "scout-cap", "--goal", "Test scout round cap", "--json"], cwd=repo, state_dir=sdir, check=True)
            tref_sc, _ = db.get_task(project.id, "scout-cap")
            r_sc = await orch.drive_task(tref_sc, prep=True)
            assert r_sc["ok"] and r_sc["outcome"] == "waiting_human", r_sc
            sc_attempts = [a for a in db.list_attempts(tref_sc.pk) if a["role"] == "scout"]
            assert len(sc_attempts) == MAX_SCOUT_ROUNDS_PER_TURN, (
                f"expected {MAX_SCOUT_ROUNDS_PER_TURN} scouts, got {len(sc_attempts)}"
            )

            # 3b. Prototyper spawn cap
            run_cli(["task", "start", "proto-cap", "--goal", "Test proto spawn cap", "--json"], cwd=repo, state_dir=sdir, check=True)
            tref_pc, _ = db.get_task(project.id, "proto-cap")
            # Pre-seed .proto-tried-escape so prototyper writes valid preview on first try
            (tref_pc.task_dir / ".proto-tried-escape").write_text("1", encoding="utf-8")
            r_pc = await orch.drive_task(tref_pc, prep=True)
            assert r_pc["ok"] and r_pc["outcome"] == "waiting_human", r_pc
            pc_attempts = [a for a in db.list_attempts(tref_pc.pk) if a["role"] == "prototyper"]
            assert len(pc_attempts) == MAX_PROTOTYPE_SPAWNS_PER_TURN, (
                f"expected {MAX_PROTOTYPE_SPAWNS_PER_TURN} prototyper, got {len(pc_attempts)}"
            )

            # 3c. Bug task safety invariant: Planner cannot bypass bug reproduction
            run_cli(["task", "start", "bug-guard", "--goal", "Fix crash", "--bug", "--json"], cwd=repo, state_dir=sdir, check=True)
            tref_bg, _ = db.get_task(project.id, "bug-guard")
            r_bg = await orch.drive_task(tref_bg, prep=True)
            assert not r_bg["ok"] and r_bg["outcome"] == "failed", r_bg
            assert "repro_command" in (r_bg.get("error") or ""), r_bg
            assert load_state(tref_bg)["stage"] == "clarify", (
                "bug task must remain in clarify when reproduction evidence is missing"
            )

            # 3d. Clarify -> ready_for_plan_gate without pre-written plan.md transitions to `plan` and drafts in same hot session
            run_cli(["task", "start", "clarify-then-plan", "--goal", "Quick tweak", "--json"], cwd=repo, state_dir=sdir, check=True)
            tref_ctp, _ = db.get_task(project.id, "clarify-then-plan")
            r_ctp = await orch.drive_task(tref_ctp, prep=True)
            assert r_ctp["ok"] and r_ctp["outcome"] == "waiting_human" and r_ctp["stage"] == "plan", r_ctp
            assert r_ctp["ready_for_approval"] is True and r_ctp.get("revision"), r_ctp
            assert load_state(tref_ctp)["spec"]["none"] is True

            # =====================================================================
            # 4. External `runweld plan import` -> Planner verification/adaptation -> Iron Gate #1
            # =====================================================================
            ext_dir = tmp / "external-plans"
            ext_dir.mkdir()
            valid_plan = ext_dir / "valid-plan.md"
            valid_plan.write_text(
                "# Imported Feature\n\n## Phases\n\n"
                "### Phase 1: Core\nTerritory: src/core.py\nWaits: none\n\nBuild core.\n\n"
                "### Phase 2: Tests\nTerritory: tests/test_core.py\nWaits: 1\n\nTest core.\n\n"
                "## Done\n\n1. Core passes — you check\n",
                encoding="utf-8",
            )
            freeform_plan = ext_dir / "freeform-notes.md"
            freeform_plan.write_text(
                "# Free-form Design Notes\n\n"
                "We need a lightweight HTTP health endpoint in `src/api.py` that returns 200 OK.\n"
                "No persistent spec rules are changed.\n",
                encoding="utf-8",
            )
            empty_plan = ext_dir / "empty-plan.md"
            empty_plan.write_text("   \n\n", encoding="utf-8")
            valid_spec = ext_dir / "valid-spec.md"
            valid_spec.write_text(
                "# Imported Spec\n\n## Why\nDefine core rule.\n\n## Spec\n"
                "+ core#imported\nAbout: Core rule\nAlways validate inputs.\nWhy: Safety.\nDone: Invalid input fails.\n",
                encoding="utf-8",
            )
            invalid_spec = ext_dir / "invalid-spec.md"
            invalid_spec.write_text(
                "# Bad Spec\n\n## Why\nMissing Done.\n\n## Spec\n+ core#broken\nAbout: Broken\nNo why or done.\n",
                encoding="utf-8",
            )
            long_summary = ext_dir / "long-summary.md"
            long_summary.write_text(" ".join(["word"] * 360) + "\n", encoding="utf-8")
            good_summary = ext_dir / "good-summary.md"
            good_summary.write_text("Concise 2-phase imported plan.\n", encoding="utf-8")

            # 4a. Valid Runweld plan import stages for Planner (NO silent bypass, NO auto-summary, NO approval revision yet!)
            run_cli(["task", "start", "imp-ok", "--goal", "Import external plan", "--json"], cwd=repo, state_dir=sdir, check=True)
            tref_imp, _ = db.get_task(project.id, "imp-ok")
            imp_res = json.loads(
                run_cli(
                    ["plan", "import", "imp-ok", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=True
                ).stdout
            )
            assert imp_res["stage"] == "plan" and imp_res["phases"] == 2 and imp_res["done_cases"] == 1, imp_res
            assert (
                imp_res["ready_for_approval"] is False
                and imp_res["processed"] is False
                and imp_res["format_compliant"] is True
            ), imp_res
            assert "revision" not in imp_res and imp_res["next_command"] == "runweld run imp-ok --prep", imp_res
            assert (tref_imp.task_dir / "imported" / "plan.md").is_file()
            assert (tref_imp.task_dir / "plan.md").is_file()
            assert not (tref_imp.task_dir / "summary.md").exists(), "plan import must not auto-synthesize summary.md"
            st_imp = load_state(tref_imp)
            assert st_imp["discovery"]["clarify"]["status"] == "pending"
            assert (
                st_imp["discovery"]["prototype"]["status"] == "skipped"
                and st_imp["discovery"]["prototype"]["skipped_by"] == "external-plan"
            )
            assert st_imp["plan"]["ready_for_approval"] is False and st_imp["plan"]["imported"]["processed"] is False

            # Before Planner processes the staged import, plan review/approve MUST fail with plan-import-pending,
            # `next` recommends `run --prep` (not approve), and UI snapshot exposes readiness='imported' & review_revision=None!
            rev_blocked = run_cli(["plan", "review", "imp-ok", "--json"], cwd=tref_imp.worktree, state_dir=sdir, check=False)
            assert rev_blocked.returncode != 0 and "plan-import-pending" in (rev_blocked.stderr + rev_blocked.stdout)
            nxt_imp = json.loads(
                run_cli(["next", "imp-ok", "--json"], cwd=tref_imp.worktree, state_dir=sdir, check=True).stdout
            )
            imp_cmds = [a.get("command") or "" for a in nxt_imp["actions"]]
            assert any("run imp-ok --prep" in c for c in imp_cmds), imp_cmds
            assert not any("plan approve" in c for c in imp_cmds), imp_cmds
            snap_imp, _ = build_global_snapshot()
            snap_imp_task = next(t for p in snap_imp["projects"] for t in p["tasks"] if t["id"] == "imp-ok")
            assert (
                snap_imp_task["plan"]["readiness"] == "draft"
                and snap_imp_task["plan"]["ready_for_approval"] is False
                and snap_imp_task["plan"]["imported"]["processed"] is False
                and snap_imp_task["plan"]["review_revision"] is None
            ), snap_imp_task["plan"]

            # Drive Planner over the staged external plan -> keeps compliant plan, drafts summary.md, stops at Iron Gate #1!
            r_imp = await orch.drive_task(tref_imp, prep=True)
            assert r_imp["ok"] and r_imp["outcome"] == "waiting_human" and r_imp["stage"] == "plan", r_imp
            assert r_imp["ready_for_approval"] is True and r_imp.get("revision"), r_imp
            st_imp_ready = load_state(tref_imp)
            assert st_imp_ready["plan"]["imported"]["processed"] is True and st_imp_ready["plan"]["ready_for_approval"] is True
            assert st_imp_ready["discovery"]["clarify"]["status"] == "done"
            assert "Verified imported Runweld plan" in st_imp_ready["discovery"]["clarify"]["result"]
            assert (tref_imp.task_dir / "summary.md").is_file()

            # Approve through Iron Gate #1 into `build`!
            ap_imp = json.loads(
                run_cli(
                    [
                        "plan", "approve", "imp-ok", "--revision", r_imp["revision"],
                        "--by", "Oleg", "--words", "approved", "--json",
                    ],
                    cwd=tref_imp.worktree,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert ap_imp["stage"] == "build" and ap_imp.get("snapshot_dir"), ap_imp
            assert (Path(ap_imp["snapshot_dir"]) / "metadata.json").is_file()

            # Refused once in `build`!
            refused_build = run_cli(
                ["plan", "import", "imp-ok", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=False
            )
            assert refused_build.returncode != 0 and "wrong-stage" in (refused_build.stderr + refused_build.stdout)

            # 4a2. Free-form (non-Runweld) external Markdown plan is staged cleanly and adapted by Planner!
            run_cli(
                ["task", "start", "imp-freeform", "--goal", "Import free-form notes", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_ff, _ = db.get_task(project.id, "imp-freeform")
            ff_res = json.loads(
                run_cli(
                    ["plan", "import", "imp-freeform", "--plan", str(freeform_plan), "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert ff_res["stage"] == "plan" and ff_res["format_compliant"] is False and ff_res["ready_for_approval"] is False, ff_res
            assert (tref_ff.task_dir / "imported" / "plan.md").read_text(encoding="utf-8") == freeform_plan.read_text(
                encoding="utf-8"
            )
            assert not (tref_ff.task_dir / "plan.md").exists(), (
                "non-compliant external plan should stay in imported/plan.md until Planner adapts it"
            )
            r_ff = await orch.drive_task(tref_ff, prep=True)
            assert r_ff["ok"] and r_ff["outcome"] == "waiting_human" and r_ff["stage"] == "plan", r_ff
            assert r_ff["ready_for_approval"] is True and r_ff.get("revision"), r_ff
            assert load_state(tref_ff)["plan"]["imported"]["processed"] is True
            assert load_state(tref_ff)["plan"]["title"] == "Adapted Freeform Feature"

            # 4b. Valid import WITH --spec and --summary, plus invalid imports refusing WITHOUT mutating state!
            run_cli(
                ["task", "start", "imp-validate", "--goal", "Test import validation", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_val, _ = db.get_task(project.id, "imp-validate")

            for bad_args, expected_err in (
                (["--plan", str(empty_plan)], "empty"),
                (["--plan", str(valid_plan), "--spec", str(invalid_spec)], "spec"),
                (["--plan", str(valid_plan), "--summary", str(long_summary)], "summary-too-long"),
                (["--plan", str(ext_dir / "missing.md")], "missing-file"),
            ):
                r_bad = run_cli(["plan", "import", "imp-validate", *bad_args, "--json"], cwd=repo, state_dir=sdir, check=False)
                assert r_bad.returncode != 0, f"expected failure for {bad_args}, got {r_bad.stdout}"
                assert expected_err in (r_bad.stderr + r_bad.stdout).lower(), (bad_args, r_bad.stderr, r_bad.stdout)
                assert load_state(tref_val)["stage"] == "clarify", f"stage must not mutate on failed import {bad_args}"
                assert not (tref_val.task_dir / "plan.md").exists(), "plan.md must not be written on failed import"
                assert not (tref_val.task_dir / "summary.md").exists(), "summary.md must not be written on failed import"

            imp_full = json.loads(
                run_cli(
                    [
                        "plan", "import", "imp-validate", "--plan", str(valid_plan),
                        "--spec", str(valid_spec), "--summary", str(good_summary), "--json",
                    ],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert (
                imp_full["stage"] == "plan"
                and imp_full["spec_none"] is False
                and imp_full["ready_for_approval"] is False
            ), imp_full
            assert (tref_val.task_dir / "summary.md").read_text(encoding="utf-8").strip() == "Concise 2-phase imported plan."

            # 4c. Bug task in clarify without reproduction refuses plan import with missing-bug-evidence
            run_cli(
                ["task", "start", "imp-bug", "--goal", "Fix bug via import", "--bug", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_ibug, _ = db.get_task(project.id, "imp-bug")
            bad_bug_imp = run_cli(
                ["plan", "import", "imp-bug", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=False
            )
            assert bad_bug_imp.returncode != 0 and "missing-bug-evidence" in (bad_bug_imp.stderr + bad_bug_imp.stdout), (
                bad_bug_imp.stderr,
                bad_bug_imp.stdout,
            )
            assert load_state(tref_ibug)["stage"] == "clarify"

            # 5. Built-in role card help works for scout and prototyper
            for role_name in ("scout", "prototyper"):
                h_res = run_cli(["help", "role", role_name], cwd=repo, state_dir=sdir, check=True)
                assert f"name: {role_name}" in h_res.stdout and "AGENTS.md" in h_res.stdout, h_res.stdout

            # =====================================================================
            # 6. Regression suite: C1, C2, M1, M2, M3, M4, m2, m3, m4, m5, m6
            # =====================================================================

            # 6a (C1): Partial parallel scout failure -> completed scout applied cleanly, retry succeeds with no deadlock!
            run_cli(
                ["task", "start", "partial-scout", "--goal", "Test partial scout failure", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_ps, _ = db.get_task(project.id, "partial-scout")
            r_ps1 = await orch.drive_task(tref_ps, prep=True)
            assert not r_ps1["ok"] and r_ps1["outcome"] == "failed", r_ps1
            ps_scouts = [a for a in db.list_attempts(tref_ps.pk) if a["role"] == "scout"]
            ok_scout = next(a for a in ps_scouts if a["subkey"].endswith("ok-scout"))
            assert ok_scout["status"] == "done" and ok_scout["applied_at"], (
                f"C1: succeeded scout must be applied: {ok_scout}"
            )
            assert (tref_ps.task_dir / "briefs" / "scout-ok-scout.md").is_file()
            # Retry MUST succeed without attempt-recovery-blocked!
            r_ps2 = await orch.drive_task(tref_ps, prep=True)
            assert r_ps2["ok"] and r_ps2["outcome"] == "waiting_human", r_ps2
            assert r_ps2["questions"] == ["Proceed after retry?"], r_ps2

            # 6b (C2): Pending unapplied done scout & prototyper recovered on _drive_prep_step re-entry!
            run_cli(
                ["task", "start", "recover-scout", "--goal", "Test scout crash recovery", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_rs, _ = db.get_task(project.id, "recover-scout")
            run_cli(["clarify", "start", "recover-scout", "--json"], cwd=tref_rs.worktree, state_dir=sdir, check=True)
            st_rs = load_state(tref_rs)
            head_rs = head_sha(tref_rs.worktree)
            rs_scope = assignment_scope(tref_rs, st_rs, "scout", "scout-1-auth")
            rs_att = db.insert_attempt(
                tref_rs.pk,
                stage="clarify",
                subkey="scout-1-auth",
                role="scout",
                provider="codex",
                model="gpt-5-mini",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "scout",
                    "scope": rs_scope,
                    "subkey": "scout-1-auth",
                    "before_head": head_rs,
                },
            )
            db.finish_attempt(
                rs_att["id"],
                status="done",
                result_head=head_rs,
                result_json={
                    "summary": "Recovered scout findings from crash",
                    "findings": ["Found auth.py"],
                    "files": ["src/app.py"],
                    "risks": [],
                },
            )
            r_rs = await orch.drive_task(tref_rs, prep=True)
            assert r_rs["ok"] and r_rs["outcome"] == "waiting_human", r_rs
            rs_after = next(a for a in db.list_attempts(tref_rs.pk) if a["id"] == rs_att["id"])
            assert rs_after["applied_at"], f"C2: pending done scout must be applied on re-entry: {rs_after}"
            assert (tref_rs.task_dir / "briefs" / "scout-auth.md").is_file()

            run_cli(
                ["task", "start", "recover-proto", "--goal", "Test proto crash recovery", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_rp, _ = db.get_task(project.id, "recover-proto")
            run_cli(["clarify", "start", "recover-proto", "--json"], cwd=tref_rp.worktree, state_dir=sdir, check=True)
            (tref_rp.task_dir / "artifacts").mkdir(parents=True, exist_ok=True)
            rp_file = tref_rp.task_dir / "artifacts" / "rec.html"
            rp_file.write_text("<h1>Recovered</h1>\n", encoding="utf-8")
            st_rp = load_state(tref_rp)
            head_rp = head_sha(tref_rp.worktree)
            rp_scope = assignment_scope(tref_rp, st_rp, "prototyper", "prototyper-1")
            rp_att = db.insert_attempt(
                tref_rp.pk,
                stage="clarify",
                subkey="prototyper-1",
                role="prototyper",
                provider="codex",
                model="gpt-5-mini",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "prototyper",
                    "scope": rp_scope,
                    "subkey": "prototyper-1",
                    "before_head": head_rp,
                },
            )
            db.finish_attempt(
                rp_att["id"],
                status="done",
                result_head=head_rp,
                result_json={"summary": "Recovered prototype preview", "artifact": "rec.html", "notes": ["Clean"]},
            )
            r_rp = await orch.drive_task(tref_rp, prep=True)
            assert r_rp["ok"] and r_rp["outcome"] == "waiting_human", r_rp
            rp_after = next(a for a in db.list_attempts(tref_rp.pk) if a["id"] == rp_att["id"])
            assert rp_after["applied_at"], f"C2: pending done prototyper must be applied on re-entry: {rp_after}"
            assert Path(load_state(tref_rp)["discovery"]["prototype"]["artifact"]).resolve() == rp_file.resolve()

            # 6b2 (C2 + R2-C1 + R2-M1):
            #  (1) Stale dead `running` scout AND stale unapplied `done` scout/planner in clarify are cleanly rejected
            #      by _recover_planner_drafts after `plan import` (using reject_unapplied=True, never attempt-not-running!).
            #  (2) Dead `running` prep worker whose scope is UNCHANGED while HEAD moved is NOT silently auto-failed!
            run_cli(
                ["task", "start", "stale-scout", "--goal", "Test stale dead/done prep cleanup", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_ss, _ = db.get_task(project.id, "stale-scout")
            st_ss = load_state(tref_ss)
            head_ss = head_sha(tref_ss.worktree)
            ss_scope = assignment_scope(tref_ss, st_ss, "scout", "scout-1-old")
            ss_att = db.insert_attempt(
                tref_ss.pk,
                stage="clarify",
                subkey="scout-1-old",
                role="scout",
                provider="codex",
                model="gpt-5-mini",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "scout",
                    "scope": ss_scope,
                    "subkey": "scout-1-old",
                    "before_head": head_ss,
                },
            )
            ss_done_scope = assignment_scope(tref_ss, st_ss, "scout", "scout-1-done-stale")
            ss_done_att = db.insert_attempt(
                tref_ss.pk,
                stage="clarify",
                subkey="scout-1-done-stale",
                role="scout",
                provider="codex",
                model="gpt-5-mini",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "scout",
                    "scope": ss_done_scope,
                    "subkey": "scout-1-done-stale",
                    "before_head": head_ss,
                },
            )
            db.finish_attempt(
                ss_done_att["id"],
                status="done",
                result_head=head_ss,
                result_json={"summary": "Stale done scout", "findings": ["Old"], "files": [], "risks": []},
            )
            run_cli(["plan", "import", "stale-scout", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=True)
            # Running `drive_task` on the imported plan must clean up BOTH stale clarify attempts and wait at Iron Gate #1!
            r_ss = await orch.drive_task(tref_ss)
            assert r_ss["ok"] and r_ss["outcome"] == "waiting_human" and r_ss["stage"] == "plan", r_ss
            ss_after = next(a for a in db.list_attempts(tref_ss.pk) if a["id"] == ss_att["id"])
            ss_done_after = next(a for a in db.list_attempts(tref_ss.pk) if a["id"] == ss_done_att["id"])
            assert ss_after["status"] == "failed" and "application_error" in json.loads(ss_after["result_json"]), ss_after
            assert (
                ss_done_after["status"] == "failed" and "application_error" in json.loads(ss_done_after["result_json"])
            ), ss_done_after
            assert json.loads(ss_done_after["result_json"]).get("summary") == "Stale done scout"

            # R2-M1: Dead `running` prep worker with UNCHANGED scope + moved HEAD must NOT be silently auto-failed!
            run_cli(
                ["task", "start", "moved-head", "--goal", "Test unchanged scope moved HEAD", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_mh, _ = db.get_task(project.id, "moved-head")
            st_mh = load_state(tref_mh)
            head_mh_before = head_sha(tref_mh.worktree)
            mh_scope = assignment_scope(tref_mh, st_mh, "scout", "scout-1-live")
            mh_att = db.insert_attempt(
                tref_mh.pk,
                stage="clarify",
                subkey="scout-1-live",
                role="scout",
                provider="codex",
                model="gpt-5-mini",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "scout",
                    "scope": mh_scope,
                    "subkey": "scout-1-live",
                    "before_head": head_mh_before,
                },
            )
            (tref_mh.worktree / "unverified.txt").write_text("external mutation\n", encoding="utf-8")
            git_run(["add", "unverified.txt"], cwd=tref_mh.worktree)
            git_run(["commit", "-m", "unverified branch mutation"], cwd=tref_mh.worktree)
            assert head_sha(tref_mh.worktree) != head_mh_before
            orch._recover_planner_drafts(tref_mh, load_state(tref_mh), db.list_attempts(tref_mh.pk))
            mh_after = next(a for a in db.list_attempts(tref_mh.pk) if a["id"] == mh_att["id"])
            assert mh_after["status"] == "running", (
                f"R2-M1: dead running prep worker with unchanged scope + moved HEAD must NOT be auto-failed: {mh_after}"
            )

            # 6c (M1): Idempotent --message handling across same request_id!
            run_cli(
                ["task", "start", "idempotent-msg", "--goal", "Test idempotent message", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_im, _ = db.get_task(project.id, "idempotent-msg")
            r_im1 = await orch.drive_task(tref_im, prep=True, request_id="req-m1-init")
            assert r_im1["ok"] and r_im1["questions"] == ["First choice?"], r_im1
            r_im2 = await orch.drive_task(tref_im, message="First answer", request_id="req-m1-reply")
            assert r_im2["ok"] and r_im2["questions"] == ["Second choice?"], r_im2
            atts_before_replay = len(db.list_attempts(tref_im.pk))
            # Replay the EXACT SAME request_id (simulating crash-before-receipt): 0 new attempts, Second choice? stays open!
            r_im2_replay = await orch.drive_task(tref_im, message="First answer", request_id="req-m1-reply")
            assert r_im2_replay["ok"] and r_im2_replay["outcome"] == "waiting_human", r_im2_replay
            assert len(db.list_attempts(tref_im.pk)) == atts_before_replay, (
                "M1: replayed request_id must spawn 0 new attempts"
            )
            st_im = load_state(tref_im)
            assert (
                len(st_im["discovery"]["clarify"]["questions"]) == 1
                and question_text(st_im["discovery"]["clarify"]["questions"][0]) == "Second choice?"
            ), st_im["discovery"]["clarify"]

            # 6d (M2): --prep / --message rejected outside preparation stages (`build`) with `invalid-prep-stage`!
            for fn in (
                lambda: orch.drive_task(tref_imp, prep=True),
                lambda: orch.drive_task(tref_imp, message="late message"),
            ):
                try:
                    await fn()
                except RunweldError as exc:
                    assert exc.code == "invalid-prep-stage", exc
                else:
                    raise AssertionError("M2: expected invalid-prep-stage in build stage")
            try:
                run_supervised(tref_imp, prep=True)
            except RunweldError as exc:
                assert exc.code == "invalid-prep-stage", exc
            else:
                raise AssertionError("M2: run_supervised must fail fast with invalid-prep-stage in build stage")

            # 6e (M3 + Decision #3.1): Untouched PLAN_TEMPLATE rejected by `plan compile`, not compiled by ask_human,
            # and ready_for_approval=False with open questions!
            run_cli(
                ["task", "start", "tmpl-plan", "--goal", "Test template plan", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_tp, _ = db.get_task(project.id, "tmpl-plan")
            complete_clarify(
                "tmpl-plan",
                result="Confirm the target platform before writing a plan.",
                cwd=tref_tp.worktree,
                state_dir=sdir,
            )
            run_cli(["prototype", "skip", "tmpl-plan", "--by", "Oleg", "--words", "skip"], cwd=tref_tp.worktree, state_dir=sdir, check=True)
            run_cli(["plan", "start", "tmpl-plan"], cwd=tref_tp.worktree, state_dir=sdir, check=True)
            bad_tmpl_compile = run_cli(["plan", "compile", "tmpl-plan", "--json"], cwd=tref_tp.worktree, state_dir=sdir, check=False)
            assert bad_tmpl_compile.returncode != 0 and "placeholder-plan" in (
                bad_tmpl_compile.stderr + bad_tmpl_compile.stdout
            )
            r_tp = await orch.drive_task(tref_tp, prep=True)
            assert r_tp["ok"] and r_tp["outcome"] == "waiting_human" and r_tp["ready_for_approval"] is False, r_tp
            assert load_state(tref_tp)["plan"]["compiled_digest"] is None, (
                "M3: untouched PLAN_TEMPLATE must not compile on ask_human"
            )
            # Even if a valid plan exists, ask_human with open questions keeps ready_for_approval=False!
            run_cli(["plan", "import", "tmpl-plan", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=True)
            r_tp2 = await orch.drive_task(tref_tp, message="Please check platform")
            assert r_tp2["ok"] and r_tp2["questions"] == ["Target platform?"] and r_tp2["ready_for_approval"] is False, r_tp2

            # 6f (M4 + Decision #1): plan import edge cases — pre-existing files untouched on error,
            #          re-import WITHOUT --spec PRESERVES existing real spec.md, legacy pre-approved spec reset,
            #          deleted bug artifact refusal, and hot planner session invalidation!
            orig_plan_text = (tref_val.task_dir / "plan.md").read_text(encoding="utf-8")
            orig_spec_text = (tref_val.task_dir / "spec.md").read_text(encoding="utf-8")
            # Legacy pre-approved spec state before re-import:
            with mutate_state(tref_val) as mst:
                mst["spec"]["status"] = "approved"
                mst["spec"]["approved"] = {"digest": "stale", "by": "Old", "words": "old", "at": "2026-01-01T00:00:00Z"}
                mst["planner_session"]["session_id"] = "01legacy0-0000-7000-8000-000000000001"
            bad_reimp = run_cli(
                ["plan", "import", "imp-validate", "--plan", str(valid_plan), "--spec", str(invalid_spec), "--json"],
                cwd=repo,
                state_dir=sdir,
                check=False,
            )
            assert bad_reimp.returncode != 0
            assert (tref_val.task_dir / "plan.md").read_text(encoding="utf-8") == orig_plan_text, (
                "M4: pre-existing plan.md must stay untouched on failed import"
            )
            assert (tref_val.task_dir / "spec.md").read_text(encoding="utf-8") == orig_spec_text, (
                "M4: pre-existing spec.md must stay untouched on failed import"
            )

            # Re-importing a new plan WITHOUT `--spec` MUST preserve existing real `<task>/spec.md` (Decision #1)!
            big_plan = ext_dir / "big-50-plan.md"
            big_lines = ["# Huge Fifty Phase Refactor Plan With Very Descriptive Title", "", "## Phases", ""]
            for pn in range(1, 51):
                waits_str = "none" if pn == 1 else str(pn - 1)
                big_lines.extend([
                    f"### Phase {pn}: Implement detailed subsystem component number {pn} with thorough verification and clean boundaries",
                    f"Territory: src/mod_{pn}.py",
                    f"Waits: {waits_str}",
                    "",
                    f"Build subsystem {pn}.",
                    "",
                ])
            big_lines.extend(["## Done", "", "1. All fifty modules pass — you check", ""])
            big_plan.write_text("\n".join(big_lines), encoding="utf-8")
            imp_big = json.loads(
                run_cli(
                    ["plan", "import", "imp-validate", "--plan", str(big_plan), "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert (
                imp_big["phases"] == 50
                and imp_big["spec_none"] is False
                and imp_big["ready_for_approval"] is False
            ), imp_big
            assert (tref_val.task_dir / "spec.md").read_text(encoding="utf-8") == orig_spec_text, (
                "Decision #1: plan import without --spec must preserve existing real spec.md"
            )
            st_val_after = load_state(tref_val)
            assert (
                st_val_after["spec"]["status"] == "checked"
                and st_val_after["spec"]["approved"] is None
                and st_val_after["spec"]["none"] is False
            ), st_val_after["spec"]
            assert st_val_after["planner_session"]["session_id"] == ""

            # Bug task with deleted artifact file MUST fail plan import with missing-bug-evidence!
            ghost_art = tref_ibug.task_dir / "artifacts" / "deleted-red.log"
            ghost_art.parent.mkdir(parents=True, exist_ok=True)
            ghost_art.write_text("FAIL\n", encoding="utf-8")
            run_cli(["clarify", "bug", "start", "imp-bug"], cwd=tref_ibug.worktree, state_dir=sdir, check=True)
            with mutate_state(tref_ibug) as mst:
                mst["discovery"]["bug"]["command"] = "pytest -k bug"
                mst["discovery"]["bug"]["artifact"] = str(ghost_art)
            ghost_art.unlink()
            bad_ghost_bug = run_cli(
                ["plan", "import", "imp-bug", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=False
            )
            assert bad_ghost_bug.returncode != 0 and "missing-bug-evidence" in (
                bad_ghost_bug.stderr + bad_ghost_bug.stdout
            )

            # `plan import` invalidates a previously live hot Planner session!
            run_cli(
                ["task", "start", "imp-sess", "--goal", "Import invalidates planner session", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_is, _ = db.get_task(project.id, "imp-sess")
            is_add_dirs = list(
                dict.fromkeys([
                    str(tref_is.task_dir),
                    str(tref_is.project.factory.root),
                    *_worktree_git_writable_dirs(tref_is.worktree),
                ])
            )
            req_is = RunRequest(prompt="Check", cwd=tref_is.worktree, model="gpt-5", full_access=True, add_dirs=is_add_dirs)
            st_is0 = load_state(tref_is)
            rec_is0, assign_is0, rep_is0 = session_record(
                st_is0, req_is, stage="clarify", subkey="prep-clarify-1", role="planner", binary=str(fake_codex)
            )
            att_is = db.insert_attempt(
                tref_is.pk,
                stage="clarify",
                subkey="prep-clarify-1",
                role="planner",
                provider="codex",
                model="gpt-5",
                effort="",
                status="running",
            )
            save_session_record(tref_is, att_is["id"], rec_is0)
            db.finish_attempt(att_is["id"], status="done", session_id="01impsess-0000-7000-8000-000000000001")
            assert (
                prior_session(
                    tref_is,
                    req_is,
                    rec_is0,
                    provider="codex",
                    stage="clarify",
                    role="planner",
                    assignment=assign_is0,
                    repair=rep_is0,
                    repair_session=None,
                )
                == "01impsess-0000-7000-8000-000000000001"
            )
            run_cli(["plan", "import", "imp-sess", "--plan", str(valid_plan), "--json"], cwd=repo, state_dir=sdir, check=True)
            st_is1 = load_state(tref_is)
            rec_is1, assign_is1, rep_is1 = session_record(
                st_is1, req_is, stage="plan", subkey="prep-plan-2", role="planner", binary=str(fake_codex)
            )
            assert (
                prior_session(
                    tref_is,
                    req_is,
                    rec_is1,
                    provider="codex",
                    stage="plan",
                    role="planner",
                    assignment=assign_is1,
                    repair=rep_is1,
                    repair_session=None,
                )
                is None
            ), "M4: plan import must invalidate hot Planner session"

            # 6g (m2): Unanswered open questions in clarify block ready_for_plan_gate when running --prep without --message!
            run_cli(
                ["task", "start", "unanswered-q", "--goal", "Test open question guard", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_uq, _ = db.get_task(project.id, "unanswered-q")
            run_cli(["clarify", "start", "unanswered-q"], cwd=tref_uq.worktree, state_dir=sdir, check=True)
            run_cli(
                ["clarify", "save", "unanswered-q", "--question", "Must human answer first?"],
                cwd=tref_uq.worktree,
                state_dir=sdir,
                check=True,
            )
            r_uq = await orch.drive_task(tref_uq, prep=True)
            assert not r_uq["ok"] and r_uq["outcome"] == "failed" and "unanswered" in (r_uq.get("error") or ""), r_uq
            st_uq = load_state(tref_uq)
            assert st_uq["stage"] == "clarify" and len(st_uq["discovery"]["clarify"]["questions"]) == 1

            # 6h (m3): Two-layer secret defense:
            #  (1) Live provider echoing a configured secret is blocked at Layer 1 by worker.py ("configured credential")
            #  (2) Defense-in-depth redaction in runner.py receipt assembly AND notify_coordinator `hc send`!
            secret_val = "RW_ULTRA_SECRET_987654"
            os.environ["RUNWELD_TEST_SECRET_TOKEN"] = secret_val
            try:
                # Layer 1: live worker echoing secret is rejected by worker.py credential guard and never leaks!
                run_cli(
                    ["task", "start", "redact-prep", "--goal", "Test live secret guard", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_rd, _ = db.get_task(project.id, "redact-prep")
                r_rd = await orch.drive_task(tref_rd, prep=True)
                assert not r_rd["ok"] and "configured credential" in (r_rd.get("error") or ""), r_rd
                assert secret_val not in json.dumps(r_rd), r_rd

                # Layer 2a: Defense-in-depth redaction in runner.py receipt assembly (pre-saved done attempt
                # whose output predates secret configuration -> recovered & redacted in reply/questions/reason/actions!)
                run_cli(
                    ["task", "start", "redact-receipt", "--goal", "Test receipt redaction", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_rr, _ = db.get_task(project.id, "redact-receipt")
                run_cli(["clarify", "start", "redact-receipt"], cwd=tref_rr.worktree, state_dir=sdir, check=True)
                st_rr = load_state(tref_rr)
                head_rr = head_sha(tref_rr.worktree)
                rr_scope = assignment_scope(tref_rr, st_rr, "planner_turn", "prep-clarify-1")
                rr_att = db.insert_attempt(
                    tref_rr.pk,
                    stage="clarify",
                    subkey="prep-clarify-1",
                    role="planner",
                    provider="codex",
                    model="gpt-5",
                    effort="",
                    status="running",
                    assignment={
                        "version": 11,
                        "schema": "planner_turn",
                        "scope": rr_scope,
                        "subkey": "prep-clarify-1",
                        "before_head": head_rr,
                    },
                )
                db.finish_attempt(
                    rr_att["id"],
                    status="done",
                    result_head=head_rr,
                    result_json={
                        "reply": f"Found secret {secret_val} in logs.",
                        "action": "ask_human",
                        "stage_action": "continue",
                        "questions": [f"Rotate {secret_val}?"],
                        "question_items": [
                            {
                                "question": f"Rotate {secret_val}?",
                                "context": f"Context {secret_val}",
                                "options": [f"Keep {secret_val}", "Rotate"],
                            }
                        ],
                        "scouts": [],
                        "prototyper": None,
                        "settled": None,
                        "artifact": None,
                        "repro_command": None,
                        "no_spec_changes": False,
                    },
                )
                r_rr = await orch.drive_task(tref_rr, prep=True)
                assert r_rr["ok"] and r_rr["outcome"] == "waiting_human", r_rr
                dump_rr = json.dumps(r_rr)
                assert secret_val not in dump_rr and "[redacted]" in dump_rr, dump_rr

                # Layer 2b: Verify notify_coordinator also redacts raw secrets even if passed unredacted!
                fake_sess = {"address": "t9", "token": "tok"}
                raw_receipt = {
                    "request_id": "a" * 32,
                    "task_uid": tref_rr.full_id,
                    "outcome": "waiting_human",
                    "reply": f"Secret reply {secret_val}",
                    "questions": [f"Secret question {secret_val}?"],
                    "next_action": "runweld run redact-receipt",
                    "worker_results": [],
                }
                with (
                    patch.object(rw_herdr, "coordinator_session", return_value=fake_sess),
                    patch.object(rw_herdr, "_run_bin", return_value=subprocess.CompletedProcess([], 0)) as mock_send,
                ):
                    assert rw_herdr.notify_coordinator(fake_sess, raw_receipt, task_ref=tref_rr) is True
                    sent_payload = mock_send.call_args.args[1][2]
                    assert secret_val not in sent_payload and "[redacted]" in sent_payload, sent_payload
            finally:
                os.environ.pop("RUNWELD_TEST_SECRET_TOKEN", None)

            # 6i (m4, m5, m6, R2-M2): Repair-chain preservation on deferred repair + fresh subkey after applied repair,
            #                         planner brief file, _draft_artifacts, UI brief bucketing!
            assert (tdir / "briefs" / "brief-prep-clarify-1.md").is_file(), "m4: planner brief file must be written"
            # Verify _draft_artifacts captured on prep-e2e step 4 (clarify -> plan with plan.md authored!)
            prep_e2e_planners = [a for a in db.list_attempts(tref.pk) if a["role"] == "planner" and a["status"] == "done"]
            last_prep_res = json.loads(prep_e2e_planners[-1]["result_json"])
            assert "_draft_artifacts" in last_prep_res and last_prep_res["_draft_artifacts"].get("plan.md"), last_prep_res
            # Verify _next_prep_subkey preserves failed-with-repair_errors subkey when repair is deferred (DaemonPaused)
            att_f = db.insert_attempt(
                tref_uq.pk,
                stage="clarify",
                subkey="prep-clarify-77",
                role="planner",
                provider="codex",
                model="gpt-5",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "planner_turn",
                    "scope": "x",
                    "subkey": "prep-clarify-77",
                    "before_head": head_sha(tref_uq.worktree),
                },
            )
            db.finish_attempt(att_f["id"], status="failed", result_json={"repair_errors": ["fix json"], "text": "{}"})
            att_def = db.insert_attempt(
                tref_uq.pk,
                stage="clarify",
                subkey="prep-clarify-77-repair-1",
                role="planner",
                provider="codex",
                model="gpt-5",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "planner_turn",
                    "scope": "x",
                    "subkey": "prep-clarify-77",
                    "before_head": head_sha(tref_uq.worktree),
                    "repair_of": att_f["id"],
                },
            )
            db.finish_attempt(att_def["id"], status="stopped", error=_UNSTARTED_DISPATCH)
            reused_sk, reused_seq = DraftingStageMixin._next_prep_subkey(tref_uq, "clarify")
            assert reused_sk == "prep-clarify-77" and reused_seq == 77, (reused_sk, reused_seq)
            # R2-M2: Once prep-clarify-77-repair-1 subsequently succeeds and receives applied_at, _next_prep_subkey MUST
            # stop scanning at applied_at and allocate a fresh subkey (prep-clarify-78), NOT loop back to prep-clarify-77!
            att_ok = db.insert_attempt(
                tref_uq.pk,
                stage="clarify",
                subkey="prep-clarify-77-repair-1",
                role="planner",
                provider="codex",
                model="gpt-5",
                effort="",
                status="running",
                assignment={
                    "version": 11,
                    "schema": "planner_turn",
                    "scope": "x",
                    "subkey": "prep-clarify-77",
                    "before_head": head_sha(tref_uq.worktree),
                    "repair_of": att_f["id"],
                },
            )
            db.finish_attempt(
                att_ok["id"],
                status="done",
                result_head=head_sha(tref_uq.worktree),
                result_json={"reply": "Repaired cleanly", "action": "ask_human", "stage_action": "continue", "questions": []},
            )
            with db.transaction() as conn:
                conn.execute("UPDATE task_attempts SET applied_at = '2026-12-16T00:00:00Z' WHERE id = ?", (att_ok["id"],))
            fresh_sk, fresh_seq = DraftingStageMixin._next_prep_subkey(tref_uq, "clarify")
            assert fresh_sk == "prep-clarify-78" and fresh_seq == 78, (
                f"R2-M2: expected fresh prep-clarify-78 after applied repair, got {(fresh_sk, fresh_seq)}"
            )
            # Verify UI BRIEF_STAGES buckets scout & brief under plan (not build)
            assert BRIEF_STAGES.get("scout") == "plan" and BRIEF_STAGES.get("brief") == "plan", BRIEF_STAGES

            # 6j: Supervised CLI `runweld run --prep` and `--message` end-to-end (clean daemon shutdown in finally!)
            run_cli(
                ["task", "start", "sup-prep", "--goal", "Test supervised prep CLI", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            try:
                sup_r1 = json.loads(
                    run_cli(
                        ["run", "sup-prep", "--prep", "--runner-bin", f"codex={fake_codex}", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                assert (
                    sup_r1["ok"]
                    and sup_r1["outcome"] == "waiting_human"
                    and sup_r1["questions"] == ["Confirm supervised mode?"]
                ), sup_r1
                sup_r2 = json.loads(
                    run_cli(
                        ["run", "sup-prep", "--message", "Confirmed supervised", "--runner-bin", f"codex={fake_codex}", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                assert (
                    sup_r2["ok"]
                    and sup_r2["outcome"] == "waiting_human"
                    and sup_r2["reply"] == "Received supervised confirmation."
                ), sup_r2
            finally:
                run_cli(["daemon", "stop"], cwd=repo, state_dir=sdir, check=False)

            # =====================================================================
            # 7. Decisions #3.1, #5, #5.2: Plan readiness / open questions across sessions,
            #    explicit `--revision` in `runweld approve`, and immutable `<task>/revisions/<rev>/` snapshots!
            # =====================================================================

            # 7a (Decision #3.1): Open Planner questions during `plan` hold back approval across CLI,
            #    Orchestrator, Dashboard, and cross-session durable handoff, even when valid plan.md + summary.md exist!
            run_cli(
                ["task", "start", "plan-open-q", "--goal", "Add retry helper", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_poq, _ = db.get_task(project.id, "plan-open-q")
            complete_clarify(
                "plan-open-q",
                result="Add a helper for retrying transient failures.",
                cwd=tref_poq.worktree,
                state_dir=sdir,
            )
            run_cli(
                ["prototype", "skip", "plan-open-q", "--by", "Oleg", "--words", "skip"],
                cwd=tref_poq.worktree,
                state_dir=sdir,
                check=True,
            )
            r_poq1 = await orch.drive_task(tref_poq, prep=True)
            assert (
                r_poq1["ok"]
                and r_poq1["stage"] == "plan"
                and r_poq1["ready_for_approval"] is True
                and r_poq1.get("revision")
            ), r_poq1
            assert plan_readiness(tref_poq.task_dir, load_state(tref_poq))["state"] == "ready_for_approval"

            # Human sends a follow-up question -> Planner asks an open question while valid plan.md + summary.md stay on disk
            r_poq2 = await orch.drive_task(tref_poq, message="Wait, check retries")
            assert r_poq2["ok"] and r_poq2["outcome"] == "waiting_human" and r_poq2["ready_for_approval"] is False, r_poq2
            assert r_poq2["questions"] == ["Should retries use exponential backoff?"], r_poq2
            assert not r_poq2.get("revision"), r_poq2

            st_poq2 = load_state(tref_poq)
            rd_poq2 = plan_readiness(tref_poq.task_dir, st_poq2)
            assert rd_poq2["state"] == "valid" and rd_poq2["ready_for_approval"] is False and len(rd_poq2["open_questions"]) == 1, rd_poq2

            # CLI `next` MUST surface `plan-questions` (NOT `plan approve`)!
            nxt_poq = json.loads(
                run_cli(["next", "plan-open-q", "--json"], cwd=tref_poq.worktree, state_dir=sdir, check=True).stdout
            )
            poq_checkpoints = [a.get("checkpoint") for a in nxt_poq["actions"] if a.get("checkpoint")]
            assert "plan-questions" in poq_checkpoints, nxt_poq
            poq_cmds = [a.get("command") or "" for a in nxt_poq["actions"]]
            assert any("--message" in c for c in poq_cmds), poq_cmds
            assert not any("plan approve" in c for c in poq_cmds), poq_cmds

            # `plan review`, `plan approve`, and `approve` MUST all refuse with `plan-open-questions`!
            for bad_gate_cmd in (
                ["plan", "review", "plan-open-q", "--json"],
                ["plan", "approve", "plan-open-q", "--revision", r_poq1["revision"], "--by", "Oleg", "--words", "force", "--json"],
                ["approve", "plan-open-q", "--revision", r_poq1["revision"], "--by", "Oleg", "--words", "force", "--no-auto", "--json"],
            ):
                r_blk = run_cli(bad_gate_cmd, cwd=tref_poq.worktree, state_dir=sdir, check=False)
                assert r_blk.returncode != 0 and "plan-open-questions" in (r_blk.stderr + r_blk.stdout), (
                    bad_gate_cmd,
                    r_blk.stderr,
                    r_blk.stdout,
                )

            # Dashboard snapshot MUST agree (readiness='valid', ready_for_approval=False, review_revision=None)
            snap_poq, _ = build_global_snapshot()
            snap_poq_task = next(t for p in snap_poq["projects"] for t in p["tasks"] if t["id"] == "plan-open-q")
            assert snap_poq_task["plan"]["readiness"] == "valid", snap_poq_task["plan"]
            assert snap_poq_task["plan"]["ready_for_approval"] is False, snap_poq_task["plan"]
            assert snap_poq_task["plan"]["review_revision"] is None, snap_poq_task["plan"]
            assert len(snap_poq_task["plan"]["questions"]) == 1, snap_poq_task["plan"]

            # Plain `drive_task` without `--prep`/`--message` pauses cleanly with 0 new attempts!
            atts_before_plain = len(db.list_attempts(tref_poq.pk))
            r_poq_plain = await orch.drive_task(tref_poq)
            assert (
                r_poq_plain["ok"]
                and r_poq_plain["outcome"] == "waiting_human"
                and r_poq_plain["ready_for_approval"] is False
            ), r_poq_plain
            assert r_poq_plain["questions"] == ["Should retries use exponential backoff?"], r_poq_plain
            assert len(db.list_attempts(tref_poq.pk)) == atts_before_plain, (
                "plain drive_task must not relaunch Planner while plan questions are open"
            )

            # Cross-session handoff preserves open plan questions for a fresh session next day!
            handoff_md, _handoff_summary = render_durable_handoff_markdown(tref_poq, st_poq2)
            assert "Should retries use exponential backoff?" in handoff_md and "Plan Discussion" in handoff_md, handoff_md

            # Human answers via `--message` -> archives into `plan.qa`, clears `plan.questions`, Planner finalizes!
            r_poq3 = await orch.drive_task(tref_poq, message="Yes, use Exponential backoff")
            assert (
                r_poq3["ok"] and r_poq3["outcome"] == "waiting_human" and r_poq3["ready_for_approval"] is True
            ), r_poq3
            rev1 = r_poq3["revision"]
            assert rev1, r_poq3
            st_poq3 = load_state(tref_poq)
            assert st_poq3["plan"]["questions"] == [] and len(st_poq3["plan"]["qa"]) >= 1, st_poq3["plan"]
            assert st_poq3["plan"]["qa"][-1]["answer"] == "Yes, use Exponential backoff", st_poq3["plan"]["qa"]

            # 7b (Decision #5): `runweld approve` on `plan` MUST require explicit `--revision` and reject stale revisions!
            bad_no_rev = run_cli(
                ["approve", "plan-open-q", "--by", "Oleg", "--words", "approve without rev", "--no-auto", "--json"],
                cwd=tref_poq.worktree,
                state_dir=sdir,
                check=False,
            )
            assert bad_no_rev.returncode != 0 and "missing-revision" in (bad_no_rev.stderr + bad_no_rev.stdout), (
                bad_no_rev.stderr,
                bad_no_rev.stdout,
            )
            bad_stale_rev = run_cli(
                [
                    "approve", "plan-open-q", "--revision", "deadbeef0000",
                    "--by", "Oleg", "--words", "stale", "--no-auto", "--json",
                ],
                cwd=tref_poq.worktree,
                state_dir=sdir,
                check=False,
            )
            assert bad_stale_rev.returncode != 0 and "review-stale" in (bad_stale_rev.stderr + bad_stale_rev.stdout), (
                bad_stale_rev.stderr,
                bad_stale_rev.stdout,
            )

            # 7c (Decision #5.2): Approving writes immutable `<task>/revisions/<rev>/` snapshots surviving edits & `prune`!
            ap1 = json.loads(
                run_cli(
                    [
                        "approve", "plan-open-q", "--revision", rev1,
                        "--by", "Oleg", "--words", "ship v1", "--no-auto", "--json",
                    ],
                    cwd=tref_poq.worktree,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert ap1["stage"] == "build" and ap1["result"]["revision"] == rev1, ap1
            snap1_dir = tref_poq.task_dir / "revisions" / rev1
            assert snap1_dir.is_dir(), f"expected snapshot dir {snap1_dir}"
            for fname in ("spec.md", "plan.md", "summary.md", "run.toml", "metadata.json"):
                assert (snap1_dir / fname).is_file(), f"missing {fname} in {snap1_dir}"
            meta1 = json.loads((snap1_dir / "metadata.json").read_text(encoding="utf-8"))
            assert (
                meta1["revision"] == rev1 and meta1["approved"]["by"] == "Oleg" and meta1["planner_executor"]["provider"]
            ), meta1
            snap1_plan_v1 = (snap1_dir / "plan.md").read_text(encoding="utf-8")
            snap1_summary_v1 = (snap1_dir / "summary.md").read_text(encoding="utf-8")

            # Edit plan.md + summary.md during `build` (add Phase 2), re-compile, re-review, re-approve -> SECOND immutable snapshot!
            (tref_poq.task_dir / "plan.md").write_text(
                "# Retry Policy Plan (Exponential v2)\n\n## Phases\n\n"
                "### Phase 1: Exponential Retries\nTerritory: src/retry.py\nWaits: none\n\nAdd exponential backoff retry helper.\n\n"
                "### Phase 2: Jitter\nTerritory: src/jitter.py\nWaits: 1\n\nAdd bounded jitter.\n\n"
                "## Done\n\n1. Exponential retries with jitter succeed — you check\n",
                encoding="utf-8",
            )
            (tref_poq.task_dir / "summary.md").write_text(
                "Two-phase exponential backoff + jitter helper.\n", encoding="utf-8"
            )
            draft_path = tref_poq.task_dir / "run.toml"
            draft_path.write_text(
                draft_path.read_text().replace(
                    '"1" = ["test -f src/retry.py"]', '"1" = ["test -f src/retry.py"]\n"2" = ["test -f src/jitter.py"]',
                )
            )
            run_cli(["plan", "compile", "plan-open-q", "--json"], cwd=tref_poq.worktree, state_dir=sdir, check=True)
            rev2_res = json.loads(
                run_cli(["plan", "review", "plan-open-q", "--json"], cwd=tref_poq.worktree, state_dir=sdir, check=True).stdout
            )
            rev2 = rev2_res["revision"]
            assert rev2 != rev1, (rev1, rev2)
            run_cli(
                ["plan", "approve", "plan-open-q", "--revision", rev2, "--by", "Oleg", "--words", "ship v2", "--json"],
                cwd=tref_poq.worktree,
                state_dir=sdir,
                check=True,
            )
            snap2_dir = tref_poq.task_dir / "revisions" / rev2
            assert snap2_dir.is_dir() and (snap2_dir / "metadata.json").is_file()
            assert (snap1_dir / "plan.md").read_text(encoding="utf-8") == snap1_plan_v1, (
                "v1 revision snapshot must stay immutable"
            )
            assert (snap1_dir / "summary.md").read_text(encoding="utf-8") == snap1_summary_v1, (
                "v1 summary snapshot must stay immutable"
            )
            assert "Jitter" in (snap2_dir / "plan.md").read_text(encoding="utf-8")
            st_poq_final = load_state(tref_poq)
            assert [r["revision"] for r in st_poq_final["plan"]["revisions"]] == [rev1, rev2], st_poq_final["plan"]["revisions"]

            # `runweld prune` MUST NEVER delete `<task>/revisions/<rev>/` snapshots!
            run_cli(["prune", "--days", "1", "--json"], cwd=repo, state_dir=sdir, check=True)
            assert (snap1_dir / "metadata.json").is_file() and (snap2_dir / "metadata.json").is_file(), (
                "prune must preserve historical revision snapshots"
            )
    finally:
        if old_hc_bin is None:
            os.environ.pop("RUNWELD_HC_BIN", None)
        else:
            os.environ["RUNWELD_HC_BIN"] = old_hc_bin


class TestRunweldPrepOrchestrator(unittest.TestCase):
    def test_structured_contracts(self) -> None:
        # =============================================================================
        # 1. Structured contracts for Scout, Prototyper, and extended Planner
        # =============================================================================
        assert MAX_SCOUTS_PER_BATCH == 3
        assert set(PLANNER_ACTIONS) == {"ask_human", "spawn_scouts", "spawn_prototyper", "ready_for_plan_gate"}
        assert set(PROTOTYPER_KINDS) == {"ui", "logic"}
        assert "scout" in SCHEMA_KINDS and "prototyper" in SCHEMA_KINDS
        assert engine_structured.validate_scout is validate_scout
        assert engine_structured.validate_prototyper is validate_prototyper
        assert engine_structured.MAX_SCOUTS_PER_BATCH == MAX_SCOUTS_PER_BATCH
        assert engine_structured.PLANNER_ACTIONS == PLANNER_ACTIONS

        # validate_scout
        sc_ok = validate_scout({
            "summary": "Mapped auth flow.",
            "findings": ["Uses JWT in src/auth.py:12"],
            "files": ["src/auth.py"],
            "risks": ["Missing refresh rotation"],
        })
        assert sc_ok == {
            "summary": "Mapped auth flow.",
            "findings": ["Uses JWT in src/auth.py:12"],
            "files": ["src/auth.py"],
            "risks": ["Missing refresh rotation"],
        }, sc_ok
        sc_empty = validate_scout({"summary": "No existing auth files found.", "findings": []})
        assert sc_empty == {"summary": "No existing auth files found.", "findings": [], "files": [], "risks": []}
        assert_raises_validation(lambda: validate_scout({"findings": ["x"]}), "summary")
        assert_raises_validation(lambda: validate_scout({"summary": "ok"}), "findings")
        assert_raises_validation(lambda: validate_scout({"summary": "ok", "findings": [""]}), "findings[0]")

        # validate_prototyper
        pr_ok = validate_prototyper({"summary": "Built preview.", "artifact": "preview.html", "notes": ["Light theme"]})
        assert pr_ok == {"summary": "Built preview.", "artifact": "preview.html", "notes": ["Light theme"]}, pr_ok
        assert_raises_validation(lambda: validate_prototyper({"summary": "ok", "artifact": "a\nb"}), "single-line")
        assert_raises_validation(lambda: validate_prototyper({"summary": "ok"}), "artifact")

        # validate_planner_turn backward compatibility & new fields
        pt_legacy_ready = validate_planner_turn({"reply": "Plan ready.", "stage_action": "ready"}, stage="plan")
        assert pt_legacy_ready["action"] == "ready_for_plan_gate"
        assert pt_legacy_ready["stage_action"] == "ready"
        assert pt_legacy_ready["questions"] == [] and pt_legacy_ready["question_items"] == []

        pt_mixed_q = validate_planner_turn(
            {
                "reply": "A couple questions.",
                "questions": [
                    "Plain question?",
                    {"question": "Output format?", "context": "CLI prints results", "options": ["Markdown", "JSON"]},
                ],
            },
            stage="clarify",
        )
        assert pt_mixed_q["action"] == "ask_human"
        assert pt_mixed_q["questions"] == ["Plain question?", "Output format?"]
        assert pt_mixed_q["question_items"] == [
            {"question": "Plain question?", "context": None, "options": []},
            {"question": "Output format?", "context": "CLI prints results", "options": ["Markdown", "JSON"]},
        ], pt_mixed_q

        pt_scouts = validate_planner_turn(
            {
                "reply": "Scouting codebase.",
                "scouts": [
                    {"label": "Auth Flow!", "focus": "Auth handlers", "prompt": "Inspect auth middleware"},
                    {"label": "Test Suite", "focus": "Tests", "prompt": "Inspect existing tests"},
                ],
            },
            stage="clarify",
        )
        assert pt_scouts["action"] == "spawn_scouts"
        assert [s["label"] for s in pt_scouts["scouts"]] == ["auth-flow", "test-suite"]

        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Too many scouts",
                    "action": "spawn_scouts",
                    "scouts": [
                        {"label": f"s{i}", "focus": "f", "prompt": "p"} for i in range(MAX_SCOUTS_PER_BATCH + 1)
                    ],
                },
                stage="clarify",
            ),
            "at most",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Duplicate labels",
                    "scouts": [
                        {"label": "Auth Flow", "focus": "f1", "prompt": "p1"},
                        {"label": "auth-flow", "focus": "f2", "prompt": "p2"},
                    ],
                },
                stage="clarify",
            ),
            "duplicate scout label",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Bad label",
                    "scouts": [{"label": "!!!", "focus": "f", "prompt": "p"}],
                },
                stage="clarify",
            ),
            "slug",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Conflict",
                    "action": "spawn_scouts",
                    "stage_action": "ready",
                    "scouts": [{"label": "a", "focus": "f", "prompt": "p"}],
                },
                stage="clarify",
            ),
            "stage_action='ready'",
        )

        pt_proto = validate_planner_turn(
            {
                "reply": "Building UI preview.",
                "prototyper": {"brief": "Create preview HTML", "kind": "ui", "artifact_name": "preview.html"},
            },
            stage="prototype",
        )
        assert pt_proto["action"] == "spawn_prototyper"
        assert pt_proto["prototyper"] == {"brief": "Create preview HTML", "kind": "ui", "artifact_name": "preview.html"}

        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Unsafe artifact name",
                    "prototyper": {"brief": "x", "artifact_name": "../escape.html"},
                },
                stage="prototype",
            ),
            "safe basename",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Slash artifact name",
                    "prototyper": {"brief": "x", "artifact_name": "sub/preview.html"},
                },
                stage="prototype",
            ),
            "safe basename",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Open Q with ready",
                    "action": "ready_for_plan_gate",
                    "questions": ["Still open?"],
                },
                stage="plan",
            ),
            "open questions",
        )
        # m1: Reject stray non-empty scouts or non-null prototyper on ask_human / ready_for_plan_gate,
        # while still accepting empty scouts: [] and prototyper: null for template compatibility.
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Stray scouts on ask_human",
                    "action": "ask_human",
                    "scouts": [{"label": "a", "focus": "f", "prompt": "p"}],
                },
                stage="clarify",
            ),
            "action='ask_human'",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Stray prototyper on ask_human",
                    "action": "ask_human",
                    "prototyper": {"brief": "x"},
                },
                stage="clarify",
            ),
            "action='ask_human'",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Stray scouts on ready",
                    "action": "ready_for_plan_gate",
                    "scouts": [{"label": "a", "focus": "f", "prompt": "p"}],
                },
                stage="plan",
            ),
            "action='ready_for_plan_gate'",
        )
        assert_raises_validation(
            lambda: validate_planner_turn(
                {
                    "reply": "Stray prototyper on ready",
                    "action": "ready_for_plan_gate",
                    "prototyper": {"brief": "x"},
                },
                stage="plan",
            ),
            "action='ready_for_plan_gate'",
        )
        pt_tmpl = validate_planner_turn(
            {
                "reply": "Template nulls ok",
                "action": "ask_human",
                "questions": ["Pick one?"],
                "scouts": [],
                "prototyper": None,
            },
            stage="clarify",
        )
        assert pt_tmpl["action"] == "ask_human" and pt_tmpl["scouts"] == [] and pt_tmpl["prototyper"] is None

        for schema_name in ("scout", "prototyper", "planner_turn"):
            schema_md = format_output_schema(schema_name, stage="clarify")
            assert "Required Output Format" in schema_md and "```json" in schema_md
            assert "runweld cli" not in schema_md.lower()

    def test_prep_orchestrator_end_to_end(self) -> None:
        asyncio.run(run_all())


if __name__ == "__main__":
    unittest.main()
