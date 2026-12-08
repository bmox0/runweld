#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 - <<'PY'
import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from v9_helpers import git_run, make_repo, run_cli

from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import load_effective_project_config, write_project_file
from runweld.runners import (
    DEFAULT_REGISTRY,
    AgyRunner,
    CodexRunner,
    OpencodeRunner,
    RunRequest,
    RunnerRegistry,
)
from runweld.state import db


def write_exec(path: Path, code: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + code, encoding="utf-8")
    path.chmod(0o755)
    return path


FAKE_AGY = r'''
import json, os, re, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("agy 1.5.15")
    sys.exit(0)

# ACP JSON-RPC over stdin/stdout
session_id = "agy-sess-1"
selected_model = ""
denied_tool = False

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
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "sessionId": session_id,
                "models": {"availableModels": [{"modelId": "gemini-3.8-pro-high"}, {"modelId": "gemini-3.8-flash-high"}]},
            },
        })
    elif method == "session/resume":
        session_id = params.get("sessionId") or session_id
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": session_id, "models": {"availableModels": []}}})
    elif method == "session/set_model":
        selected_model = params.get("modelId") or ""
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        prompt = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))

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

        # Handle Judge brief
        if "Judge Brief" in prompt:
            tid = os.environ["RUNWELD_TASK_ID"]
            subprocess.run(
                ["runweld", "judge", "verdict", "pass", tid, "--report", "All checks and review green", "--engine", "agy", "--predicted", "pass"],
                check=True,
            )
            reply = f"Verdict pass recorded ({selected_model})."
        elif "Verify Brief" in prompt:
            tid = os.environ["RUNWELD_TASK_ID"]
            m_cycle = re.search(r"--cycle (\d+)", prompt)
            m_head = re.search(r"--head ([0-9a-f]+)", prompt)
            cap = Path(os.environ["RUNWELD_TASK_PATH"]) / "artifacts" / "verify-1.txt"
            cap.parent.mkdir(parents=True, exist_ok=True)
            cap.write_text("case 1 passed\n", encoding="utf-8")
            subprocess.run(
                [
                    "runweld", "review", "verify", "result", tid,
                    "--cycle", m_cycle.group(1), "--head", m_head.group(1),
                    "--case", "1", "--outcome", "passed", "--capture", str(cap),
                ],
                check=True,
            )
            reply = "Verified case 1."
        elif "Planner Session" in prompt:
            reply = f"Planner reply on {selected_model}"
        elif "Task Manager" in prompt:
            reply = "Manager status: looking healthy."
        else:
            reply = f"OK from agy ({selected_model})"

        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"text": reply},
        }}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 25}}})
'''

FAKE_CODEX = r'''
import json, os, re, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.168.0")
    sys.exit(0)

prompt = sys.stdin.read()
last_file = None
if "-o" in sys.argv:
    last_file = Path(sys.argv[sys.argv.index("-o") + 1])

print(json.dumps({"type": "thread.started", "thread_id": "codex-t-1"}), flush=True)

if "Reviewer Brief" in prompt:
    tid = os.environ["RUNWELD_TASK_ID"]
    m = re.search(r"runweld review complete (\S+) --assignment (\S+) --range ([^\s`]+)", prompt)
    assert m, f"missing review complete cmd in {prompt}"
    subprocess.run(
        ["runweld", "review", "complete", m.group(1), "--assignment", m.group(2), "--range", m.group(3)],
        check=True,
    )
    reply = "Review clean: 0 defects."
else:
    sandbox = sys.argv[sys.argv.index("-s") + 1] if "-s" in sys.argv else ""
    reply = f"codex-ok sandbox={sandbox}"

print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 80, "output_tokens": 20, "cached_input_tokens": 10}}), flush=True)
if last_file:
    last_file.write_text(reply, encoding="utf-8")
'''

FAKE_OPENCODE = r'''
import json, os, re, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("opencode 2.1.0")
    sys.exit(0)

prompt = sys.stdin.read()
print(json.dumps({"type": "step_start", "sessionID": "oc-sess-42"}), flush=True)

if "Implementer Brief" in prompt:
    tid = os.environ["RUNWELD_TASK_ID"]
    m_phase = re.search(r"Phase (\d+):", prompt)
    m_terr = re.search(r"\*\*Territory:\*\*\s*(.+)", prompt)
    assert m_phase and m_terr
    phase_n = m_phase.group(1)
    rel_file = m_terr.group(1).strip().split(",")[0].strip()
    target = Path.cwd() / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"# implemented by phase {phase_n}\nVALUE_{phase_n} = {phase_n}\n", encoding="utf-8")
    # Retry briefly on concurrent git index.lock across parallel phases
    for _ in range(15):
        r1 = subprocess.run(["git", "add", rel_file], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r1.returncode == 0:
            r2 = subprocess.run(["git", "commit", "-m", f"feat: phase {phase_n}", "--", rel_file], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if r2.returncode == 0:
                break
        import time; time.sleep(0.1)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(
        [
            "runweld", "build", "phase", "report", phase_n, tid,
            "--became", f"Implemented {rel_file}", "--commit", sha,
            "--check", "scripts/check", "passed",
        ],
        check=True,
    )
    reply = f"Phase {phase_n} committed at {sha[:8]}"
else:
    ro = "OPENCODE_CONFIG_CONTENT" in os.environ
    reply = f"opencode-ok readonly={ro}"

print(json.dumps({"type": "text", "sessionID": "oc-sess-42", "part": {"text": reply}}), flush=True)
print(json.dumps({"type": "step_finish", "sessionID": "oc-sess-42", "part": {"tokens": {"input": 60, "output": 15, "cache": {"read": 5}}}}), flush=True)
'''


async def main() -> None:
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
        agy_bin = write_exec(bins / "agy", FAKE_AGY)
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

        oc_res = await OpencodeRunner().run(
            RunRequest(
                prompt="hello",
                cwd=tmp,
                model="deepseek/v3",
                read_only=True,
                binary_override=str(oc_bin),
            )
        )
        assert oc_res.ok and "readonly=True" in oc_res.text and oc_res.session_id == "oc-sess-42", oc_res
        assert oc_res.usage.input_tokens == 60 and oc_res.usage.output_tokens == 15

        # 2. `runweld tools check --json` works cleanly
        tools_out = json.loads(run_cli(["tools", "check", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
        runner_names = [r["name"] for r in tools_out["runners"]]
        assert runner_names == ["agy", "codex", "opencode"], runner_names

        # 3. Full E2E autonomous parallel 2-phase DAG -> Review (parallel checks+codex+agy) -> Judge -> Land -> Human Gate
        factory_dir = tmp / "factory"
        repo = make_repo(tmp, "demo")
        run_cli(
            [
                "factory", "init", "work", str(factory_dir),
                "--primary-provider", "agy", "--primary-model", "gemini-3.8-pro", "--primary-effort", "high",
                "--secondary-provider", "opencode", "--secondary-model", "deepseek/v3",
            ],
            cwd=tmp, state_dir=sdir, check=True,
        )
        run_cli(
            [
                "project", "onboard", "--factory", "work",
                "--phase-check", "scripts/check",
                "--full-check", "scripts/check",
                "--required-check", "scripts/check",
            ],
            cwd=repo, state_dir=sdir, check=True,
        )
        pref = db.get_project_by_key("work", "demo")
        eff = load_effective_project_config(pref)
        eff["executors"]["reviewer"] = {"provider": "codex", "model": "gpt-5.4", "effort": "high"}
        eff["executors"]["verifier"] = {"provider": "agy", "model": "gemini-3.8-flash", "effort": "high"}
        eff["executors"]["manager"] = {"provider": "agy", "model": "gemini-3.8-flash"}
        write_project_file(pref, eff)

        started = json.loads(
            run_cli(["task", "start", "parallel-demo", "--goal", "Build A and B in parallel", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
        )
        tree, tdir = Path(started["worktree"]), Path(started["task_dir"])

        orch = TaskOrchestrator(
            binary_overrides={"agy": str(agy_bin), "codex": str(codex_bin), "opencode": str(oc_bin)},
            max_parallel_phases=2,
        )
        events = []
        orch.subscribe(events.append)

        tref, _ = db.get_task(pref.id, "parallel-demo")
        # Interactive planner chat turn
        chat_res = await orch.send_chat(tref, "Let's plan this task")
        assert chat_res["ok"] and "Planner reply" in chat_res["message"]["text"]

        # Skip discovery, approve spec & 2-phase parallel plan
        run_cli(["grill", "skip", "--reason", "clear"], cwd=tree, state_dir=sdir, check=True)
        run_cli(["prototype", "skip", "--reason", "none"], cwd=tree, state_dir=sdir, check=True)
        run_cli(["spec", "start"], cwd=tree, state_dir=sdir, check=True)
        (tdir / "spec.md").write_text(
            "# Parallel Spec\n\n## Why\nShip fast.\n\n## Spec\n+ core#ab\nAbout: Core\nProvide modules A and B.\nWhy: Needed.\nDone: Both exist.\n",
            encoding="utf-8",
        )
        run_cli(["spec", "check"], cwd=tree, state_dir=sdir, check=True)
        run_cli(["spec", "approve", "--by", "Oleg", "--words", "ok"], cwd=tree, state_dir=sdir, check=True)

        run_cli(["plan", "start"], cwd=tree, state_dir=sdir, check=True)
        (tdir / "plan.md").write_text(
            "# Parallel Demo\n\nGate: normal\n\n## Phases\n\n"
            "### Phase 1: Module A\nTerritory: src/a.py\nWaits: none\n\n"
            "### Phase 2: Module B\nTerritory: src/b.py\nWaits: none\n\n"
            "## Done\n\n1. Modules A and B import cleanly\n",
            encoding="utf-8",
        )
        (tdir / "summary.md").write_text("Two parallel phases.\n", encoding="utf-8")
        run_cli(["plan", "compile"], cwd=tree, state_dir=sdir, check=True)
        rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=sdir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=tree, state_dir=sdir, check=True)

        # Drive autonomously through parallel Build -> parallel Review -> Judge -> Land -> Human Gate!
        run_res = await orch.drive_task(tref)
        assert run_res["ok"], f"drive failed: {run_res}"
        assert run_res["outcome"] == "waiting_human", run_res
        assert run_res["stage"] == "human-gate", run_res

        assert (tree / "src" / "a.py").is_file()
        assert (tree / "src" / "b.py").is_file()
        assert (tree / "docs" / "spec").is_dir()

        # Manager read-only Q&A works at human-gate
        mgr_res = await orch.ask_manager(tref, "How did it go?")
        assert mgr_res["ok"] and "Manager status" in mgr_res["message"]["text"]

        # Verify SQLite telemetry recorded every stage/role attempt with real token totals!
        attempts = db.list_attempts(tref.pk)
        roles_seen = {a["role"] for a in attempts}
        assert {"planner", "implementer", "checks", "reviewer", "verifier", "judge", "manager"} <= roles_seen, roles_seen
        assert all(a["status"] == "done" for a in attempts), attempts
        assert sum(a["input_tokens"] + a["output_tokens"] for a in attempts) > 0
        assert any(ev["type"] == "attempt.started" for ev in events)
        assert any(ev["type"] == "run.finished" for ev in events)

asyncio.run(main())
print("ok")
PY
