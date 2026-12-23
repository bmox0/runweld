"""Stage 2 runner and pure-IoC orchestrator end-to-end tests."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest

from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import load_project_knowledge, read_project_file, write_project_file
from runweld.factory.detect import detect_repo_facts, ensure_agents_symlink, find_node_modules_dirs
from runweld.git_ops.worktree import _lockfiles_match, clone_worktree_deps
from runweld.runners import AgyRunner, CodexRunner, OpencodeRunner, RunRequest
from runweld.runners.agy import agy_model_id, group_agy_models
from runweld.runners.opencode import parse_opencode_models_output
from runweld.state import db
from cli_helpers import HELPERS_DIR, complete_clarify, make_repo, run_cli, satisfy_baseline, stop_test_runtime, write_run_contract


def write_exec(path: Path, code: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + code, encoding="utf-8")
    path.chmod(0o755)
    return path


# ZERO `runweld` CLI invocations inside ANY fake runner! Pure Inversion of Control.
FAKE_AGY = r'''
import json, os, re, subprocess, sys, time, tomllib
from pathlib import Path
from cli_helpers import verification_steps

if "--version" in sys.argv:
    print("agy 1.5.15")
    sys.exit(0)

session_id = "agy-sess-1"
selected_model = ""
resuming = False
system_prompt_append = ""

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        meta = params.get("_meta") or {}
        system_prompt_append = (((meta.get("antigravity") or {}).get("systemPrompt") or {}).get("append") or "")
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "sessionId": session_id,
                "models": {"availableModels": [{"modelId": "gemini-3.8-pro-high"}, {"modelId": "gemini-3.8-flash-high"}]},
            },
        })
    elif method == "session/resume":
        resuming = True
        session_id = params.get("sessionId") or session_id
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": session_id, "models": {"availableModels": []}}})
    elif method == "session/set_model":
        selected_model = params.get("modelId") or ""
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        prompt = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        if "TEST_RESUME_AGY" in prompt:
            assert resuming and session_id == "agy-sess-1"
            assert "current brief" in prompt

        # Test read-only permission enforcement if requested
        if "TEST_READONLY_WRITE" in prompt:
            send({
                "jsonrpc": "2.0",
                "id": 9001,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"toolCallId": "tc1", "name": "write_file", "rawInput": {"Path": "hack.txt"}},
                    "options": [{"kind": "allow_once", "optionId": "allow"}, {"kind": "reject_once", "optionId": "reject"}],
                },
            })
            resp = json.loads(sys.stdin.readline())
            opt = ((resp.get("result") or {}).get("outcome") or {}).get("optionId")
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"text": f"perm={opt} model={selected_model}"},
            }}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 40, "outputTokens": 12}}})
            continue

        if "TEST_BG_TOOL_AGY" in prompt:
            assert "Headless Runweld worker mode" in system_prompt_append, system_prompt_append
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call", "toolCallId": "bg-1", "name": "run_command",
                "args": {"CommandLine": "scripts/test"}, "status": "in_progress",
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"text": "Running checks in the background; waiting for completion."},
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "usage_update", "used": 100, "size": 1000}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 50, "outputTokens": 15}}})
            time.sleep(0.15)
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call_update", "toolCallId": "bg-1", "name": "run_command", "status": "completed", "output": "ok",
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk", "content": {"text": "{\"status\": \"done\", \"bg\": true}"},
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "usage_update", "used": 140, "size": 1000}}})
            continue

        if "TEST_BG_CHAINED_AGY" in prompt:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call", "toolCallId": "bg-c1", "name": "run_command", "status": "in_progress",
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk", "content": {"text": "Waiting for step 1..."},
            }}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 30, "outputTokens": 10}}})
            time.sleep(0.1)
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call_update", "toolCallId": "bg-c1", "name": "run_command", "status": "completed",
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "usage_update", "used": 120, "size": 1000}}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call", "toolCallId": "bg-c2", "name": "run_command", "status": "in_progress",
            }}})
            time.sleep(0.1)
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "tool_call_update", "toolCallId": "bg-c2", "name": "run_command", "status": "completed",
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk", "content": {"text": "{\"chained\": 2}"},
            }}})
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "usage_update", "used": 160, "size": 1000}}})
            continue

        if "TEST_API_ERROR_AGY" in prompt:
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"text": "⚠ FAILED_PRECONDITION (code 400): User location is not supported for the API use."},
            }}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 0, "outputTokens": 0}}})
            continue

        # Handle Judge brief (fresh session, full diagnostic tool access, pure JSON, blind to runweld!)
        if "Judge Brief" in prompt:
            assert not resuming, "Judge must start fresh"
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
            payload = {
                "verdict": "pass",
                "report": "All checks, re-review, and E2E screenshots passed cleanly.",
                "predicted": "pass",
                "retro": "no",
                "decisions": [],
                "changes": [{"behavior": "Implemented planned feature", "plan_ref": "Phase 1"}],
            }
            reply = "Assessment complete.\n```json\n" + json.dumps(payload) + "\n```"
        elif "Verify Brief" in prompt:
            assert "Artifacts directory:" in prompt
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
            task_dir = Path(os.environ["RUNWELD_TASK_PATH"])
            art_dir = task_dir / "artifacts"
            run = tomllib.loads((task_dir / "run.toml").read_text())
            subprocess.run([sys.executable, "-B", "-c", "from src.a import VALUE_1; from src.b import VALUE_2; assert (VALUE_1, VALUE_2) == (1, 2)"], check=True)
            art_dir.mkdir(parents=True, exist_ok=True)
            # Save a minimal valid PNG header as screenshot evidence
            shot = art_dir / "case-1.png"
            shot.write_bytes(b"\x89PNG\r\n\x1a\nfake-e2e-screenshot")
            payload = {
                "summary": "Verified Done case #1 with screenshot.",
                "results": [
                    {
                        "case": 1,
                        "outcome": "passed",
                        "steps": verification_steps(task_dir, 1, run=run, capture=shot),
                        "width": 1440,
                    }
                ],
            }
            reply = "```json\n" + json.dumps(payload) + "\n```"
        elif "Task Manager" in prompt:
            raise AssertionError("Removed Task Manager prompt must not be invoked")
        elif "Setup Assistant" in prompt and "Runweld Factory" in prompt:
            assert "Read-only mode:" in prompt, "project sync MUST run read-only"
            if "Only keep scripts/test in required" in prompt:
                payload = {
                    "reply": "Updated required checks to scripts/test only.",
                    "summary": "Trimmed required checks to scripts/test.",
                    "apply": True,
                    "checks": {"required": ["scripts/test"]},
                }
            else:
                payload = {
                    "reply": "Configured Python checks, worktree setup, and AGENTS.md.",
                    "summary": "Detected Python repo with scripts/check, scripts/test, and dev server.",
                    "apply": True,
                    "checks": {
                        "phase": ["scripts/check"],
                        "full": ["scripts/check", "scripts/test"],
                        "required": ["scripts/check", "scripts/test"],
                        "build": None,
                    },
                    "runtime": {
                        "workspace": "worktree",
                        "setup": "echo copying from $RUNWELD_SOURCE_CHECKOUT\necho ready",
                        "env_files": [".env.local", ".env.example"],
                        "dev": "python3 -m http.server",
                        "url": "http://127.0.0.1:8000",
                        "e2e": "Run Playwright against http://127.0.0.1:$RUNWELD_PORT",
                        "port": True,
                        "data_dir": True,
                    },
                    "finish": {"how": "ff-only", "target": "main"},
                    "env_vars": [{"name": "API_BASE_URL", "description": "Backend base URL"}],
                    "agents_mode": "generate",
                    "agents_md": "# Demo Project\n\n## Environment\n- Lint: `scripts/check`\n",
                    "knowledge_md": "# Knowledge\n- Docs live in `docs/`.\n",
                }
            reply = "```json\n" + json.dumps(payload) + "\n```"
        else:
            reply = f"OK from agy ({selected_model})"

        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"text": reply},
        }}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 25}}})
'''

FAKE_CODEX = r'''
import json, os, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.168.0")
    sys.exit(0)

prompt = sys.stdin.read()
last_file = None
if "-o" in sys.argv:
    last_file = Path(sys.argv[sys.argv.index("-o") + 1])

sandbox = sys.argv[sys.argv.index("-s") + 1] if "-s" in sys.argv else ""
session_id = "01abcdef-0000-7000-8000-000000000000"
if "TEST_INVALID_SESSION" in prompt and "resume" in sys.argv:
    print(json.dumps({"type": "error", "message": "session missing"}), flush=True)
    sys.exit(1)
if "TEST_PERSIST" in prompt or "TEST_RESUME" in prompt:
    assert sys.argv[1:4] == ["-a", "never", "exec"]
    assert "--ephemeral" not in sys.argv
    assert sys.argv[sys.argv.index("-m") + 1] == "gpt-5.4"
    assert 'model_reasoning_effort="high"' in sys.argv
    assert "sandbox_workspace_write.network_access=true" in sys.argv
    assert f"sandbox_workspace_write.writable_roots={json.dumps([os.getcwd()])}" in sys.argv
    if "TEST_RESUME" in prompt:
        assert sys.argv[4] == "resume" and sys.argv[-2:] == [session_id, "-"], sys.argv
        assert 'sandbox_mode="workspace-write"' in sys.argv
        assert "Current explicit brief" in prompt
    else:
        assert sandbox == "workspace-write"
else:
    assert "--ephemeral" in sys.argv
print(json.dumps({"type": "thread.started", "thread_id": session_id}), flush=True)

if "Reviewer Brief" in prompt:
    # Fresh ephemeral session with workspace-write sandbox and worker blindness!
    assert sandbox == "workspace-write", f"Reviewer runs with workspace-write, got {sandbox!r}"
    assert "--ephemeral" in sys.argv, "Reviewer must run in a fresh ephemeral session"
    assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
    marker = Path(os.environ["RUNWELD_TASK_PATH"]) / ".reviewer-count"
    count = int(marker.read_text()) if marker.is_file() else 0
    marker.write_text(str(count + 1))
    import re as _re
    cov = [{"req": r, "status": "verified", "evidence": "Checked in fixture"} for r in _re.findall(r"^- `((?:done|spec):[^`]+)`", prompt, _re.M)]
    if count == 0 and os.environ.get("RUNWELD_TASK_ID") == "parallel-demo":
        # First review finds a defect to exercise the full IoC fix loop!
        payload = {
            "summary": "Found 1 minor defect in src/a.py.",
            "findings": [
                {
                    "kind": "defect",
                    "where": "src/a.py:2",
                    "text": "Export FIXED_FLAG in src/a.py",
                }
            ],
            "coverage": cov,
        }
    else:
        payload = {
            "summary": "Clean review: 0 defects.",
            "findings": [],
            "coverage": cov,
        }
    reply = "Review complete.\n```json\n" + json.dumps(payload) + "\n```"
else:
    reply = f"codex-ok sandbox={sandbox}"

print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 80, "output_tokens": 20, "cached_input_tokens": 10}}), flush=True)
if last_file:
    last_file.write_text(reply, encoding="utf-8")
'''

FAKE_OPENCODE = r'''
import json, os, re, subprocess, sys, time
from pathlib import Path

if "--version" in sys.argv:
    print("opencode 2.1.0")
    sys.exit(0)
if len(sys.argv) > 1 and sys.argv[1] == "models":
    print("openai/gpt-5.4\nanthropic/claude-sonnet-4")
    sys.exit(0)

prompt = sys.stdin.read()
resume_session = sys.argv[sys.argv.index("-s") + 1] if "-s" in sys.argv else None
session_id = resume_session or f"oc-sess-{os.getpid()}"
print(json.dumps({"type": "step_start", "sessionID": session_id}), flush=True)

def git_commit_paths(msg, paths):
    for _ in range(25):
        r1 = subprocess.run(["git", "add", *paths], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r1.returncode == 0:
            r2 = subprocess.run(["git", "commit", "-m", msg, "--", *paths], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if r2.returncode == 0:
                return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        time.sleep(0.1)
    raise RuntimeError(f"git commit failed for {paths}")

if "failed validation" in prompt and "implementer_phase" in prompt:
    assert resume_session and "Implementer Brief" in prompt
    # Auto-repair turn for Phase 2!
    payload = {
        "status": "done",
        "became": "Implemented src/b.py cleanly (repaired JSON)",
        "commits": [],  # Also tests commit auto-inference from Git!
        "checks": {"test -f src/b.py": "passed"},
        "interfaces": "VALUE_2",
        "decisions": [],
    }
    reply = "```json\n" + json.dumps(payload) + "\n```"
elif "Implementer Brief" in prompt:
    assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
    m_phase = re.search(r"Phase (\d+):", prompt)
    m_terr = re.search(r"\*\*Territory:\*\*\s*(.+)", prompt)
    m_grants = re.search(r"\*\*Grants:\*\*\s*(.+)", prompt)
    assert m_phase and m_terr
    phase_n = int(m_phase.group(1))
    rel_file = m_terr.group(1).strip().split(",")[0].strip()
    grants = m_grants.group(1).strip() if m_grants else "none"

    if os.environ.get("RUNWELD_TASK_ID") == "blocked-demo" and "shared.py" not in grants:
        payload = {
            "status": "blocked",
            "reason": "needs_grant",
            "question": "Need permission to edit shared.py for shared constant",
            "paths": ["shared.py"],
            "partial_became": "Analyzed territory; waiting for shared.py grant",
        }
        reply = "Blocked.\n```json\n" + json.dumps(payload) + "\n```"
    elif os.environ.get("RUNWELD_TASK_ID") == "question-demo":
        payload = {
            "status": "blocked",
            "reason": "question",
            "question": "Should empty query return all items or require explicit input?",
            "paths": [],
            "partial_became": "Need product decision before implementing",
        }
        reply = "Blocked.\n```json\n" + json.dumps(payload) + "\n```"
    else:
        target = Path.cwd() / rel_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# implemented by phase {phase_n}\nVALUE_{phase_n} = {phase_n}\n", encoding="utf-8")
        paths_to_commit = [rel_file]
        if os.environ.get("RUNWELD_TASK_ID") == "blocked-demo" and "shared.py" in grants:
            sh = Path.cwd() / "shared.py"
            sh.write_text("SHARED = True\n", encoding="utf-8")
            paths_to_commit.append("shared.py")
        sha = git_commit_paths(f"feat: phase {phase_n}", paths_to_commit)
        if phase_n == 2 and os.environ.get("RUNWELD_TASK_ID") == "parallel-demo":
            # Intentionally return malformed (non-JSON) output first to exercise 1-turn auto-repair!
            reply = "I finished phase 2 and committed it, forgot JSON block!"
        else:
            payload = {
                "status": "done",
                "became": f"Implemented {rel_file}",
                "commits": [sha],
                "checks": {f"test -f {rel_file}": "passed"},
                "interfaces": f"VALUE_{phase_n}",
                "decisions": [
                    {
                        "question": "Keep constant uppercase?",
                        "source": "src/a.py",
                        "answer": "Yes",
                        "why": "Matches Python convention",
                        "cost": "Trivial rename",
                    }
                ] if phase_n == 1 else [],
            }
            reply = "Done.\n```json\n" + json.dumps(payload) + "\n```"
elif "Fix Brief" in prompt:
    assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
    p = Path.cwd() / "src" / "a.py"
    p.write_text(p.read_text(encoding="utf-8") + "FIXED_FLAG = True\n", encoding="utf-8")
    sha = git_commit_paths("fix: export FIXED_FLAG in src/a.py", ["src/a.py"])
    payload = {
        "status": "done",
        "became": "Exported FIXED_FLAG in src/a.py",
        "commits": [sha],
    }
    reply = "Fixed.\n```json\n" + json.dumps(payload) + "\n```"
elif "Land Brief" in prompt:
    assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
    # Keep tree identical to verified backup and return real Markdown human review guide (with sandbox: link to verify sanitization)
    payload = {
        "guide": (
            "# Review Guide — parallel-demo\n\n"
            "## What to check\n"
            "- Open `src/a.py` and `src/b.py` (including `FIXED_FLAG = True`).\n"
            "- Inspect E2E screenshot [case-1](sandbox:/tmp/case-1.png) (`artifacts/case-1.png`).\n\n"
            "## Recorded decisions\n"
            "- DEC-1: Kept constant uppercase.\n"
        ),
        "merge_message": None,
        "commits_shaped": True,
        "history_note": "Retain the independently scoped phase commits and the review fix.",
    }
    reply = "Land complete.\n```json\n" + json.dumps(payload) + "\n```"
else:
    ro = "OPENCODE_CONFIG_CONTENT" in os.environ
    if "TEST_RESUME_OPENCODE" in prompt:
        assert resume_session and "--standalone" in sys.argv and "current brief" in prompt
    reply = f"opencode-ok readonly={ro}"

print(json.dumps({"type": "text", "sessionID": session_id, "part": {"text": reply}}), flush=True)
print(json.dumps({"type": "step_finish", "sessionID": session_id, "part": {"tokens": {"input": 60, "output": 15, "cache": {"read": 5}}}}), flush=True)
'''


async def _run_stage2_runners() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        sdir = tmp / "state"
        os.environ["RUNWELD_STATE_DIR"] = str(sdir)
        os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
        os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"
        os.environ["GIT_AUTHOR_NAME"] = "Test"
        os.environ["GIT_AUTHOR_EMAIL"] = "test@example.com"
        os.environ["GIT_COMMITTER_NAME"] = "Test"
        os.environ["GIT_COMMITTER_EMAIL"] = "test@example.com"

        bins = tmp / "fake-bins"
        bins.mkdir()
        agy_bin = write_exec(bins / "agy", f"import sys\nsys.path.insert(0, {str(HELPERS_DIR)!r})\n" + FAKE_AGY)
        codex_bin = write_exec(bins / "codex", FAKE_CODEX)
        oc_bin = write_exec(bins / "opencode", FAKE_OPENCODE)

        # 1. Direct unit checks on each of the 3 runners (readOnly, effort, session, usage)
        agy_res = await AgyRunner().run(
            RunRequest(
                prompt="TEST_READONLY_WRITE",
                cwd=tmp,
                model="gemini-3.8-pro",
                effort="high",
                read_only=True,
                binary_override=str(agy_bin),
            )
        )
        assert agy_res.ok, agy_res.error
        assert "perm=reject" in agy_res.text and "model=gemini-3.8-pro-high" in agy_res.text, agy_res.text
        assert agy_res.session_id == "agy-sess-1"
        assert agy_res.usage.input_tokens == 40 and agy_res.usage.output_tokens == 12
        agy_resume = await AgyRunner().run(RunRequest(
            prompt="TEST_RESUME_AGY current brief", cwd=tmp, model="gemini-3.8-pro", effort="high",
            resume_session=agy_res.session_id, binary_override=str(agy_bin), read_only=True,
        ))
        assert agy_resume.ok and agy_resume.session_id == agy_res.session_id, agy_resume
        agy_bg = await AgyRunner().run(RunRequest(
            prompt="TEST_BG_TOOL_AGY", cwd=tmp, model="gemini-3.8-pro", effort="medium",
            binary_override=str(agy_bin),
        ))
        assert agy_bg.ok and agy_bg.text == '{"status": "done", "bg": true}', agy_bg
        agy_chain = await AgyRunner().run(RunRequest(
            prompt="TEST_BG_CHAINED_AGY", cwd=tmp, model="gemini-3.8-pro", effort="medium",
            binary_override=str(agy_bin),
        ))
        assert agy_chain.ok and agy_chain.text == '{"chained": 2}', agy_chain
        agy_err = await AgyRunner().run(RunRequest(
            prompt="TEST_API_ERROR_AGY", cwd=tmp, model="gemini-3.8-pro", effort="medium",
            binary_override=str(agy_bin),
        ))
        assert not agy_err.ok and "FAILED_PRECONDITION" in agy_err.error, agy_err

        codex_res = await CodexRunner().run(
            RunRequest(
                prompt="hello",
                cwd=tmp,
                model="gpt-5.4",
                effort="high",
                read_only=True,
                binary_override=str(codex_bin),
            )
        )
        assert codex_res.ok and "sandbox=read-only" in codex_res.text, codex_res
        assert codex_res.usage.input_tokens == 80 and codex_res.usage.output_tokens == 20
        codex_options = dict(
            cwd=tmp.resolve(),
            model="gpt-5.4",
            effort="high",
            persist_session=True,
            add_dirs=[str(tmp.resolve())],
            binary_override=str(codex_bin),
        )
        persisted = await CodexRunner().run(RunRequest(prompt="TEST_PERSIST", **codex_options))
        assert persisted.ok and persisted.session_id, persisted
        resumed = await CodexRunner().run(RunRequest(
            prompt="TEST_RESUME Current explicit brief",
            resume_session=persisted.session_id,
            **codex_options,
        ))
        assert resumed.ok and resumed.session_id == persisted.session_id, resumed
        invalid = await CodexRunner().run(RunRequest(
            prompt="TEST_INVALID_SESSION",
            resume_session="01abcdef-0000-7000-8000-000000000001",
            **codex_options,
        ))
        assert not invalid.ok and invalid.error == "session missing", invalid

        oc_res = await OpencodeRunner().run(
            RunRequest(
                prompt="hello",
                cwd=tmp,
                model="deepseek/v3",
                read_only=True,
                binary_override=str(oc_bin),
            )
        )
        assert oc_res.ok and "readonly=True" in oc_res.text and oc_res.session_id, oc_res
        assert oc_res.usage.input_tokens == 60 and oc_res.usage.output_tokens == 15
        oc_resume = await OpencodeRunner().run(RunRequest(
            prompt="TEST_RESUME_OPENCODE current brief", cwd=tmp, model="deepseek/v3",
            resume_session=oc_res.session_id, binary_override=str(oc_bin), read_only=True,
        ))
        assert oc_resume.ok and oc_resume.session_id == oc_res.session_id, oc_resume

        # 2. `runweld tools check --json` works cleanly
        tools_out = json.loads(run_cli(["tools", "check", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
        runner_names = [r["name"] for r in tools_out["runners"]]
        assert runner_names == ["agy", "claude", "codex", "opencode"], runner_names

        # 3. Full Pure-IoC E2E: parallel 2-phase DAG (with auto-repair + commit inference) ->
        #    Review (checks + RO codex defect + agy E2E screenshot) -> auto-Fix -> clean Re-review ->
        #    RO Judge pass -> Lander real guide -> Human Gate -> Accept -> Finish cleanup!
        factory_dir = tmp / "factory"
        repo = make_repo(tmp, "demo")
        run_cli(["factory", "init", "work", str(factory_dir)], cwd=tmp, state_dir=sdir, check=True)
        run_cli(
            ["profile", "add", "fixture", "--factory", "work",
             "--primary", "gemini-3.8-pro", "--primary-provider", "agy", "--primary-effort", "high",
             "--secondary", "deepseek/v3", "--secondary-provider", "opencode"],
            cwd=tmp, state_dir=sdir, check=True,
        )
        run_cli(
            [
                "project", "onboard", "--factory", "work", "--profile", "fixture",
                "--phase-check", "scripts/check",
                "--full-check", "scripts/check",
                "--required-check", "scripts/check",
            ],
            cwd=repo, state_dir=sdir, check=True,
        )
        pref = db.get_project_by_key("work", "demo")
        project_cfg = read_project_file(pref)
        project_cfg.setdefault("executors", {})["reviewer"] = {"provider": "codex", "model": "gpt-5.4", "effort": "high"}
        project_cfg["executors"]["verifier"] = {"provider": "agy", "model": "gemini-3.8-flash", "effort": "high"}
        write_project_file(pref, project_cfg)

        started = json.loads(
            run_cli(["task", "start", "parallel-demo", "--goal", "Build A and B in parallel", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
        )
        tree, tdir = Path(started["worktree"]), Path(started["task_dir"])

        orch = TaskOrchestrator(
            binary_overrides={"agy": str(agy_bin), "codex": str(codex_bin), "opencode": str(oc_bin)},
            max_parallel_phases=2,
        )
        assert not hasattr(orch, "ask_manager"), "ask_manager must be removed from TaskOrchestrator"
        assert not hasattr(orch, "start_session_background"), "start_session_background must be removed from TaskOrchestrator"
        events = []
        orch.subscribe(events.append)

        tref, _ = db.get_task(pref.id, "parallel-demo")
        # drive_task on clarify returns waiting_human without spawning any nested LLM
        clarify_drive = await orch.drive_task(tref)
        assert clarify_drive["ok"] and clarify_drive["outcome"] == "waiting_human" and clarify_drive["stage"] == "clarify", clarify_drive
        assert db.list_attempts(tref.pk) == [], "clarify drive_task must NOT spawn an LLM"

        # Deterministic handoff via CLI writes handoff.md with zero LLM attempts
        ho_res = json.loads(
            run_cli(
                [
                    "handoff", "parallel-demo",
                    "--text", "# Custom Handoff\n\nBuild A and B in parallel.",
                    "--summary", "Custom parallel handoff",
                    "--json",
                ],
                cwd=tree, state_dir=sdir, check=True,
            ).stdout
        )
        assert ho_res["ok"] and (tdir / "handoff.md").is_file(), ho_res
        assert "Build A and B in parallel." in (tdir / "handoff.md").read_text(encoding="utf-8")
        assert db.list_attempts(tref.pk) == [], "deterministic handoff must NOT spawn an LLM"

        complete_clarify(result="Implement modules A and B with independent checks.", cwd=tree, state_dir=sdir)
        run_cli(["prototype", "skip", "--by", "Oleg", "--words", "none"], cwd=tree, state_dir=sdir, check=True)
        run_cli(["spec", "start"], cwd=tree, state_dir=sdir, check=True)
        (tdir / "spec.md").write_text(
            "# Parallel Spec\n\n## Why\nShip fast.\n\n## Spec\n+ core#ab\nAbout: Core\nProvide modules A and B.\nWhy: Needed.\nDone: Both exist.\n",
            encoding="utf-8",
        )
        run_cli(["spec", "check"], cwd=tree, state_dir=sdir, check=True)

        run_cli(["plan", "start"], cwd=tree, state_dir=sdir, check=True)
        (tdir / "plan.md").write_text(
            "# Parallel Demo\n\n## Phases\n\n"
            "### Phase 1: Module A\nTerritory: src/a.py\nWaits: none\n\n"
            "### Phase 2: Module B\nTerritory: src/b.py\nWaits: none\n\n"
            "## Done\n\n1. Modules A and B import cleanly\n",
            encoding="utf-8",
        )
        (tdir / "summary.md").write_text("Two parallel phases.\n", encoding="utf-8")
        write_run_contract(tdir, phase_checks={1: ["test -f src/a.py"], 2: ["test -f src/b.py"]}, verification={1: {
            "setup": "Use both committed modules in the worktree",
            "action": "Import src.a and src.b in Python",
            "interactions": ["Read VALUE_1 and VALUE_2 from the modules"],
            "expected": "The imports succeed and the values are 1 and 2",
            "cleanup": "Use Python -B to leave no import cache",
            "needs": [], "mocks": [],
        }})
        run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
        satisfy_baseline(cwd=tree, state_dir=sdir)
        rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree, state_dir=sdir, check=True)

        run_res = await orch.drive_task(tref)
        assert run_res["ok"], f"drive failed: {run_res}"
        assert run_res["outcome"] == "waiting_human", run_res
        assert run_res["stage"] == "human-gate", run_res

        assert "FIXED_FLAG = True" in (tree / "src" / "a.py").read_text(encoding="utf-8")
        assert (tree / "src" / "b.py").is_file()
        assert (tree / "docs" / "spec").is_dir()
        assert (tdir / "artifacts" / "case-1.png").is_file()
        guide_text = (tdir / "guide.md").read_text(encoding="utf-8")
        assert "Inspect E2E screenshot" in guide_text
        assert "sandbox:/" not in guide_text and "[case-1](/tmp/case-1.png)" in guide_text, guide_text
        assert (tdir / "briefs").is_dir() and (tdir / "logs").is_dir()

        # Verify auto-repair fired on Phase 2 and succeeded
        assert any(ev["type"] == "attempt.repairing" and ev["subkey"] == "phase-2" for ev in events), events

        # Verify SQLite telemetry recorded every autonomous engine role including lander + structured result_json!
        attempts = db.list_attempts(tref.pk)
        phase_sessions = {a["subkey"]: a["session_id"] for a in attempts if a["subkey"].startswith("phase-")}
        assert phase_sessions["phase-1"] != phase_sessions["phase-2"], phase_sessions
        assert phase_sessions["phase-2"] == phase_sessions["phase-2-repair-1"], phase_sessions
        roles_seen = {a["role"] for a in attempts}
        assert {"implementer", "checks", "reviewer", "verifier", "judge", "lander"} <= roles_seen, roles_seen
        # Deferred verifier: must run ONLY ONCE (after defect fix + clean re-review), never wasted on dirty initial review!
        verifier_attempts = [a for a in attempts if a["role"] == "verifier"]
        assert len(verifier_attempts) == 1, f"expected deferred verifier to run once, got {len(verifier_attempts)}: {verifier_attempts}"
        structured_attempts = [a for a in attempts if a["role"] in ("implementer", "reviewer", "verifier", "judge", "lander") and a["result_json"]]
        assert len(structured_attempts) >= 6, structured_attempts
        assert sum(a["input_tokens"] + a["output_tokens"] for a in attempts) > 0
        assert any(ev["type"] == "run.finished" for ev in events)

        # Accept & Finish -> verify deterministic report.md is generated and briefs/logs are retained under TTL!
        run_cli(["human-gate", "accept", "parallel-demo", "--by", "Oleg", "--words", "ship it"], cwd=tree, state_dir=sdir, check=True)
        fin = json.loads(run_cli(["finish", "apply", "parallel-demo", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert fin["status"] == "merged", fin
        assert (tdir / "report.md").is_file(), "deterministic report.md must be written on finish"
        assert "parallel-demo" in (tdir / "report.md").read_text(encoding="utf-8")
        assert (tdir / "briefs").is_dir() and (tdir / "logs").is_dir(), "fresh task retains briefs/ and logs/ under 30d TTL"
        for durable in ("run.toml", "handoff.md", "spec.md", "plan.md", "summary.md", "guide.md", "judge.md", "report.md"):
            assert (tdir / durable).is_file(), f"missing durable artifact {durable}"
        assert (tdir / "artifacts" / "case-1.png").is_file(), "E2E screenshot must be preserved after finish"

        # 4. Non-conflicting `needs_grant` is auto-granted by Engine without interrupting the human,
        #    while a genuine product `question` blocker pauses cleanly as waiting_human!
        b_started = json.loads(
            run_cli(["task", "start", "blocked-demo", "--goal", "Test needs_grant auto-grant", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
        )
        b_tree, b_tdir = Path(b_started["worktree"]), Path(b_started["task_dir"])
        complete_clarify(result="Implement module C using the shared constant.", cwd=b_tree, state_dir=sdir)
        run_cli(["prototype", "skip", "--by", "Oleg", "--words", "none"], cwd=b_tree, state_dir=sdir, check=True)
        run_cli(["plan", "start"], cwd=b_tree, state_dir=sdir, check=True)
        (b_tdir / "plan.md").write_text(
            "# Blocked Demo\n\n## Phases\n\n"
            "### Phase 1: Module C\nTerritory: src/c.py\nWaits: none\n\n"
            "## Done\n\n1. Module C exists — you check\n",
            encoding="utf-8",
        )
        (b_tdir / "summary.md").write_text("One phase needing grant.\n", encoding="utf-8")
        write_run_contract(b_tdir, phase_checks={1: ["test -f src/c.py"]})
        run_cli(["plan", "compile"], cwd=b_tree, state_dir=sdir, check=True)
        satisfy_baseline(cwd=b_tree, state_dir=sdir)
        b_rev = json.loads(run_cli(["plan", "review", "--json"], cwd=b_tree, state_dir=sdir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "--revision", b_rev, "--by", "Oleg", "--words", "go"], cwd=b_tree, state_dir=sdir, check=True)

        b_tref, _ = db.get_task(pref.id, "blocked-demo")
        b_res = await orch.drive_task(b_tref)
        assert b_res["ok"] and b_res["outcome"] == "waiting_human" and b_res["stage"] == "human-gate", b_res
        assert (b_tree / "src" / "c.py").is_file() and (b_tree / "shared.py").is_file()
        _, b_st_after = db.get_task(pref.id, "blocked-demo")
        assert "shared.py" in (b_st_after["plan"]["phases"][0].get("grants") or []), b_st_after["plan"]["phases"][0]
        # Manual-only plan (all Done cases marked `— you check`) MUST skip E2E verifier cleanly!
        b_attempts = db.list_attempts(b_tref.pk)
        assert not any(a["role"] == "verifier" for a in b_attempts), b_attempts
        granted_attempts = [a for a in b_attempts if a["subkey"] == "phase-1"]
        assert len(granted_attempts) == 2 and granted_attempts[0]["session_id"] == granted_attempts[1]["session_id"], granted_attempts

        # Genuine product `question` blocker MUST pause and emit task.blocked!
        q_started = json.loads(
            run_cli(["task", "start", "question-demo", "--goal", "Test product question pause", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
        )
        q_tree, q_tdir = Path(q_started["worktree"]), Path(q_started["task_dir"])
        complete_clarify(result="Implement module Q after deciding how empty queries work.", cwd=q_tree, state_dir=sdir)
        run_cli(["prototype", "skip", "--by", "Oleg", "--words", "none"], cwd=q_tree, state_dir=sdir, check=True)
        run_cli(["plan", "start"], cwd=q_tree, state_dir=sdir, check=True)
        (q_tdir / "plan.md").write_text(
            "# Question Demo\n\n## Phases\n\n"
            "### Phase 1: Module Q\nTerritory: src/q.py\nWaits: none\n\n"
            "## Done\n\n1. Module Q exists — you check\n",
            encoding="utf-8",
        )
        (q_tdir / "summary.md").write_text("One phase with product question.\n", encoding="utf-8")
        write_run_contract(q_tdir, phase_checks={1: ["test -f src/q.py"]})
        run_cli(["plan", "compile"], cwd=q_tree, state_dir=sdir, check=True)
        satisfy_baseline(cwd=q_tree, state_dir=sdir)
        q_rev = json.loads(run_cli(["plan", "review", "--json"], cwd=q_tree, state_dir=sdir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "--revision", q_rev, "--by", "Oleg", "--words", "go"], cwd=q_tree, state_dir=sdir, check=True)

        q_tref, _ = db.get_task(pref.id, "question-demo")
        q_res = await orch.drive_task(q_tref)
        assert q_res["ok"] and q_res["outcome"] == "waiting_human" and q_res["stage"] == "build", q_res
        nxt_q = json.loads(run_cli(["next", "question-demo", "--json"], cwd=q_tree, state_dir=sdir, check=True).stdout)
        assert nxt_q.get("build_blocker") and nxt_q["build_blocker"]["reason"] == "question", nxt_q
        assert nxt_q["actions"][0]["kind"] == "ask" and nxt_q["actions"][0]["checkpoint"] == "build-blocker", nxt_q["actions"]
        assert any(ev["type"] == "task.blocked" and ev["task_id"] == "question-demo" for ev in events)

        # 5. Live model discovery across agy, codex, and opencode (pure fixtures)
        grouped, def_agy = group_agy_models(
            [
                {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
                {"modelId": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"},
                {"modelId": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
            ],
            current_model_id="gemini-4-neon-high",
        )
        assert def_agy == "gemini-4-neon"
        assert grouped[0] == {"id": "gemini-4-neon", "name": "Gemini 4 Neon", "efforts": ["low", "high", "xhigh"], "default_effort": "high"}
        assert grouped[1] == {"id": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)", "efforts": [], "default_effort": ""}
        assert agy_model_id("gemini-4-neon", None, ["gemini-4-neon-high", "gemini-4-neon-low"]) == "gemini-4-neon-high"

        agy_disc = await AgyRunner().list_models(binary_override=str(agy_bin))
        assert agy_disc["ok"] and any(m["id"] == "gemini-3.8-pro" for m in agy_disc["models"]), agy_disc

        codex_home = tmp / "codex-home"
        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
        (codex_home / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-6.3-astra",
                            "display_name": "GPT-6.3-Astra",
                            "visibility": "list",
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "max"}],
                        },
                        {"slug": "internal-hidden", "display_name": "Hidden", "visibility": "hide"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        old_ch = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(codex_home)
        try:
            cdx_disc = await CodexRunner().list_models(binary_override=str(codex_bin))
            assert cdx_disc["ok"] and cdx_disc["default_model"] == "gpt-6.3-astra", cdx_disc
            assert len(cdx_disc["models"]) == 1 and cdx_disc["models"][0]["efforts"] == ["low", "medium", "max"], cdx_disc
        finally:
            if old_ch is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_ch

        oc_parsed = parse_opencode_models_output("Fetching...\nopenai/gpt-5.4\nanthropic/claude-sonnet-4\nopenai/gpt-5.4\n")
        assert [m["id"] for m in oc_parsed] == ["openai/gpt-5.4", "anthropic/claude-sonnet-4"]

        # CLI `runweld tools models <provider> [--refresh] [--json]` using fake binaries on PATH
        models_env = {
            "PATH": f"{bins}:{os.environ.get('PATH', '')}",
            "CODEX_HOME": str(codex_home),
        }
        cli_cdx = json.loads(
            run_cli(["tools", "models", "codex", "--json"], cwd=tmp, env=models_env, state_dir=sdir, check=True).stdout
        )
        assert cli_cdx["ok"] and cli_cdx["provider"] == "codex" and cli_cdx["default_model"] == "gpt-6.3-astra", cli_cdx
        assert [m["id"] for m in cli_cdx["models"]] == ["gpt-6.3-astra"], cli_cdx

        cli_agy = json.loads(
            run_cli(["tools", "models", "agy", "--refresh", "--json"], cwd=tmp, env=models_env, state_dir=sdir, check=True).stdout
        )
        assert cli_agy["ok"] and cli_agy["provider"] == "agy" and any(m["id"] == "gemini-3.8-pro" for m in cli_agy["models"]), cli_agy

        cli_oc = json.loads(
            run_cli(["tools", "models", "opencode", "--json"], cwd=tmp, env=models_env, state_dir=sdir, check=True).stdout
        )
        assert cli_oc["ok"] and cli_oc["provider"] == "opencode", cli_oc
        assert [m["id"] for m in cli_oc["models"]] == ["openai/gpt-5.4", "anthropic/claude-sonnet-4"], cli_oc

        bad_mod = run_cli(["tools", "models", "bogus", "--json"], cwd=tmp, env=models_env, state_dir=sdir)
        assert bad_mod.returncode == 1 and "unknown-provider" in (bad_mod.stderr + bad_mod.stdout), (bad_mod.returncode, bad_mod.stdout, bad_mod.stderr)

        # 6. AGENTS.md symlink helper & deterministic detect_repo_facts skip hidden and dist-* dirs
        (repo / "AGENTS.md").write_text("# Repo AGENTS\nReal source of truth.\n", encoding="utf-8")
        assert ensure_agents_symlink(pref, force=True) is True
        assert pref.agents_path.is_symlink()
        kn_sym = load_project_knowledge(pref)
        assert kn_sym["agents_symlink"] is True and "Real source of truth." in (kn_sym["agents_md"] or "")

        (repo / ".ai-workflow" / "proto" / "node_modules" / "x").mkdir(parents=True)
        (repo / "apps" / "server" / "dist-server" / "node_modules" / "y").mkdir(parents=True)
        (repo / "apps" / "desktop" / "node_modules" / "z").mkdir(parents=True)
        nm_found = find_node_modules_dirs(repo)
        assert nm_found == ["apps/desktop/node_modules"], f"must skip hidden and dist-* dirs: {nm_found}"
        facts = detect_repo_facts(repo)
        assert facts["has_agents_md"] is True and facts["node_modules_dirs"] == ["apps/desktop/node_modules"]

        # 7. APFS CoW dependency cloning (`clone_worktree_deps`): requires lockfile AND complete monorepo clone
        cow_nolock_src = tmp / "cow-nolock-src"
        cow_nolock_dst = tmp / "cow-nolock-dst"
        (cow_nolock_src / "node_modules" / "pkg").mkdir(parents=True)
        cow_nolock_dst.mkdir()
        assert _lockfiles_match(cow_nolock_src, cow_nolock_dst) is False, "no lockfile must NOT count as matching"
        dep_nolock = clone_worktree_deps(cow_nolock_src, cow_nolock_dst)
        assert dep_nolock["all_cloned"] is True and dep_nolock["lockfiles_match"] is False, dep_nolock

        cow_src = tmp / "cow-src"
        cow_dst = tmp / "cow-dst"
        (cow_src / "node_modules" / "pkg").mkdir(parents=True)
        (cow_src / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (cow_src / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        cow_dst.mkdir()
        (cow_dst / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        dep_res = clone_worktree_deps(cow_src, cow_dst)
        assert dep_res["cloned"] == ["node_modules"] and dep_res["all_cloned"] is True and dep_res["lockfiles_match"] is True, dep_res
        assert (cow_dst / "node_modules" / "pkg" / "index.js").is_file()
        stop_test_runtime(repo, sdir)


class TestStage2Runners(unittest.TestCase):
    def test_stage2_runners_and_pure_ioc_pipeline(self) -> None:
        asyncio.run(_run_stage2_runners())


if __name__ == "__main__":
    unittest.main()
