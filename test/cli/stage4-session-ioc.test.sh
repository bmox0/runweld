#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from v9_helpers import make_repo, run_cli
from runweld.factory.config import load_effective_project_config, write_project_file
from runweld.state import db


def write_exec(path: Path, code: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + code, encoding="utf-8")
    path.chmod(0o755)
    return path


# Pure IoC fake Agy runner (handles planner_turn, handoff, judge, manager — ZERO `runweld` CLI calls!)
FAKE_AGY = r'''
import json, os, re, sys
from pathlib import Path

if "--version" in sys.argv:
    print("agy 1.5.15")
    sys.exit(0)

tdir = Path(os.environ["RUNWELD_TASK_PATH"])
counter_file = tdir / ".agy-session-counter"
resumed_log = tdir / ".agy-resumed-log"

def next_sid():
    n = int(counter_file.read_text()) + 1 if counter_file.is_file() else 1
    counter_file.write_text(str(n))
    return f"agy-s-{n}"

session_id = ""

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
        session_id = next_sid()
        with resumed_log.open("a", encoding="utf-8") as fh:
            fh.write(f"new:{session_id}\n")
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": session_id, "models": {"availableModels": []}}})
    elif method == "session/resume":
        session_id = params.get("sessionId") or next_sid()
        with resumed_log.open("a", encoding="utf-8") as fh:
            fh.write(f"resume:{session_id}\n")
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": session_id, "models": {"availableModels": []}}})
    elif method == "session/set_model":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        prompt = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))

        if "Handoff Synthesis" in prompt:
            assert "Read-only mode:" in prompt, "Handoff MUST run with read_only=True"
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
            payload = {
                "handoff_markdown": (
                    "# Handoff — full-ioc\n\n"
                    "- **Goal:** Add greeting helper\n"
                    "- **Decided:** Default greeting is 'Hello' (simple, matches CLI).\n"
                    "- **Rejected:** Uppercase mode — rejected by human as unnecessary complexity.\n"
                ),
                "summary": "Settled default 'Hello' greeting; rejected uppercase mode",
            }
            reply = "```json\n" + json.dumps(payload) + "\n```"
        elif "Task Manager (Read-Only)" in prompt:
            assert "Read-only mode:" in prompt, "Manager MUST run with read_only=True"
            reply = "Manager report: greeting helper implemented, reviewed, and landed cleanly."
        elif "Judge Brief" in prompt:
            assert "Read-only mode:" in prompt, "Judge MUST run with read_only=True"
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
            payload = {
                "verdict": "pass",
                "report": "Checks and review passed cleanly.",
                "predicted": "pass",
                "decisions": [],
            }
            reply = "```json\n" + json.dumps(payload) + "\n```"
        elif "failed validation" in prompt and "planner_turn" in prompt:
            # Repair turn for either invalid spec.md or cyclic plan.md!
            if "spec check failed" in prompt:
                (tdir / "spec.md").write_text(
                    "# Greeting Spec\n\n## Why\nProvide a reusable greeting helper.\n\n## Spec\n"
                    "+ greet#default\nAbout: Greeting\nReturn 'Hello, <name>!' by default.\n"
                    "Why: Consistent user greeting.\nDone: greet('World') returns 'Hello, World!'.\n",
                    encoding="utf-8",
                )
                payload = {
                    "reply": "Fixed spec.md and validated format.",
                    "stage_action": "ready",
                    "questions": [],
                    "settled": "Spec ready for approval",
                }
            elif "plan compile failed" in prompt:
                (tdir / "plan.md").write_text(
                    "# Greeting Plan\n\nGate: small\n\n## Phases\n\n"
                    "### Phase 1: Greeting module\nTerritory: src/greet.py\nWaits: none\n\n"
                    "## Done\n\n1. `greet('World')` returns `'Hello, World!'` — you check\n",
                    encoding="utf-8",
                )
                (tdir / "summary.md").write_text("One phase creating src/greet.py.\n", encoding="utf-8")
                payload = {
                    "reply": "Fixed DAG cycle in plan.md and wrote summary.md.",
                    "stage_action": "ready",
                    "questions": [],
                    "settled": "Plan compiled cleanly",
                }
            else:
                payload = {"reply": "Repaired.", "stage_action": "continue", "questions": []}
            reply = "```json\n" + json.dumps(payload) + "\n```"
        elif "Planner Session" in prompt:
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower()
            user_part = prompt.split("## Human message", 1)[-1]
            if "**Current stage:** `grill`" in prompt:
                if "Start grill" in user_part:
                    payload = {
                        "reply": "Should greeting default to 'Hello'?",
                        "stage_action": "continue",
                        "questions": ["Should greeting default to 'Hello'?"],
                        "settled": "Goal understood",
                    }
                elif "Confirm after handoff" in user_part:
                    assert "Rejected:" in prompt and "Uppercase mode" in prompt, "handoff.md must be injected into fresh session!"
                    payload = {
                        "reply": "Handoff received cleanly. Ready to move on!",
                        "stage_action": "ready",
                        "questions": [],
                        "settled": "Default Hello confirmed; uppercase mode rejected",
                    }
                else:
                    payload = {
                        "reply": "Got it — default 'Hello', no uppercase mode. Ready for approval.",
                        "stage_action": "ready",
                        "questions": [],
                        "settled": "Default Hello confirmed; uppercase mode rejected",
                    }
            elif "**Current stage:** `spec`" in prompt:
                assert "Rejected:" in prompt, "spec stage must receive handoff.md!"
                # Intentionally write an INVALID spec.md first (missing Why:) to exercise engine auto-repair!
                (tdir / "spec.md").write_text(
                    "# Greeting Spec\n\n## Why\nProvide greeting.\n\n## Spec\n+ greet#default\nAbout: Greeting\nReturn Hello.\n",
                    encoding="utf-8",
                )
                payload = {
                    "reply": "Drafted spec.md.",
                    "stage_action": "ready",
                    "questions": [],
                    "settled": "Spec drafted",
                }
            elif "**Current stage:** `plan`" in prompt:
                assert "Rejected:" in prompt, "plan stage must receive handoff.md!"
                # Intentionally write a CYCLIC plan.md first to exercise engine auto-repair!
                (tdir / "plan.md").write_text(
                    "# Cyclic Plan\n\nGate: small\n\n## Phases\n\n"
                    "### Phase 1: A\nTerritory: src/a.py\nWaits: 2\n\n"
                    "### Phase 2: B\nTerritory: src/b.py\nWaits: 1\n\n"
                    "## Done\n\n1. Works — you check\n",
                    encoding="utf-8",
                )
                payload = {
                    "reply": "Drafted plan.md.",
                    "stage_action": "ready",
                    "questions": [],
                    "settled": "Plan drafted",
                }
            else:
                payload = {"reply": "OK", "stage_action": "continue", "questions": []}
            reply = "```json\n" + json.dumps(payload) + "\n```"
        else:
            reply = "OK"

        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"text": reply},
        }}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 50, "outputTokens": 20}}})
'''

FAKE_CODEX = r'''
import json, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

prompt = sys.stdin.read()
last_file = Path(sys.argv[sys.argv.index("-o") + 1]) if "-o" in sys.argv else None
sandbox = sys.argv[sys.argv.index("-s") + 1] if "-s" in sys.argv else ""
assert sandbox == "read-only", f"Reviewer must be read-only, got {sandbox!r}"
assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()

payload = {"summary": "Clean review: 0 defects.", "findings": []}
reply = "```json\n" + json.dumps(payload) + "\n```"
print(json.dumps({"type": "thread.started", "thread_id": "c-1"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": reply}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 10}}), flush=True)
if last_file:
    last_file.write_text(reply, encoding="utf-8")
'''

FAKE_OPENCODE = r'''
import json, subprocess, sys
from pathlib import Path

if "--version" in sys.argv:
    print("opencode 2.1.0")
    sys.exit(0)

prompt = sys.stdin.read()
assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower() and "orchestrator" not in prompt.lower()
print(json.dumps({"type": "step_start", "sessionID": "oc-1"}), flush=True)

if "Implementer Brief" in prompt:
    target = Path.cwd() / "src" / "greet.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('def greet(name: str = "World") -> str:\n    return f"Hello, {name}!"\n', encoding="utf-8")
    subprocess.run(["git", "add", "src/greet.py"], check=True)
    subprocess.run(["git", "commit", "-m", "feat: add greeting helper", "--", "src/greet.py"], check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    payload = {
        "status": "done",
        "became": "Added src/greet.py with default Hello greeting",
        "commits": [sha],
        "checks": {"scripts/check": "passed"},
        "interfaces": "greet(name)",
        "decisions": [],
    }
    reply = "```json\n" + json.dumps(payload) + "\n```"
elif "Land Brief" in prompt:
    payload = {
        "guide": "# Review Guide — full-ioc\n\n- Check `src/greet.py`: `greet('World') == 'Hello, World!'`.\n",
        "merge_message": None,
        "commits_shaped": True,
    }
    reply = "```json\n" + json.dumps(payload) + "\n```"
else:
    reply = "ok"

print(json.dumps({"type": "text", "sessionID": "oc-1", "part": {"text": reply}}), flush=True)
print(json.dumps({"type": "step_finish", "sessionID": "oc-1", "part": {"tokens": {"input": 30, "output": 10}}}), flush=True)
'''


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

    bins = tmp / "bins"
    bins.mkdir()
    agy_bin = write_exec(bins / "agy", FAKE_AGY)
    codex_bin = write_exec(bins / "codex", FAKE_CODEX)
    oc_bin = write_exec(bins / "opencode", FAKE_OPENCODE)
    rbins = [
        "--runner-bin", f"agy={agy_bin}",
        "--runner-bin", f"codex={codex_bin}",
        "--runner-bin", f"opencode={oc_bin}",
    ]

    factory_dir = tmp / "factory"
    repo = make_repo(tmp, "app")
    run_cli(
        [
            "factory", "init", "work", str(factory_dir),
            "--primary-provider", "agy", "--primary-model", "gemini-3.8-pro",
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
    pref = db.get_project_by_key("work", "app")
    eff = load_effective_project_config(pref)
    eff["executors"]["reviewer"] = {"provider": "codex", "model": "gpt-5.4"}
    eff["executors"]["manager"] = {"provider": "agy", "model": "gemini-3.8-flash"}
    write_project_file(pref, eff)

    started = json.loads(
        run_cli(["task", "start", "full-ioc", "--goal", "Add greeting helper", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    tree, tdir = Path(started["worktree"]), Path(started["task_dir"])

    # 1. Grill turn 1 (auto-starts grill, saves open question)
    t1 = json.loads(
        run_cli(["session", "full-ioc", "-m", "Start grill", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert t1["ok"] and t1["stage"] == "grill" and not t1["ready_for_approval"]
    assert len(t1["questions"]) == 1

    # 2. Grill turn 2 (resumes same session, clears question, ready)
    t2 = json.loads(
        run_cli(["session", "full-ioc", "-m", "Yes default Hello; reject uppercase mode", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert t2["ok"] and t2["ready_for_approval"] and t2["questions"] == []
    resumed_entries = (tdir / ".agy-resumed-log").read_text(encoding="utf-8").splitlines()
    assert resumed_entries == ["new:agy-s-1", "resume:agy-s-1"], resumed_entries

    # 3. Manual mid-grill `runweld handoff` -> writes handoff.md & resets planner session_id!
    ho = json.loads(
        run_cli(["handoff", "full-ioc", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ho["ok"] and ho["handoff_count"] == 1
    assert (tdir / "handoff.md").is_file()
    assert "Uppercase mode" in (tdir / "handoff.md").read_text(encoding="utf-8")

    # Next turn MUST start a fresh session (`new:agy-s-2`) and receive handoff.md!
    t3 = json.loads(
        run_cli(["session", "full-ioc", "-m", "Confirm after handoff", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert t3["ok"] and t3["ready_for_approval"]
    resumed_entries = (tdir / ".agy-resumed-log").read_text(encoding="utf-8").splitlines()
    assert resumed_entries[-1] == "new:agy-s-2", resumed_entries

    # 4. Approve grill -> auto-handoff #2 + advances to prototype!
    ap_grill = json.loads(
        run_cli(["approve", "full-ioc", "--by", "Oleg", "--words", "grill done", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_grill["ok"] and ap_grill["approved_stage"] == "grill" and ap_grill["stage"] == "prototype"
    assert ap_grill["handoff"] and ap_grill["handoff"]["handoff_count"] == 2

    # 5. Skip prototype -> advances to spec!
    sk_proto = json.loads(
        run_cli(["skip", "full-ioc", "--reason", "Simple helper", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert sk_proto["ok"] and sk_proto["skipped_stage"] == "prototype" and sk_proto["stage"] == "spec"

    # 6. Spec turn -> intentionally invalid spec.md -> engine runs `spec check` + auto-repairs -> ready!
    t_spec = json.loads(
        run_cli(["session", "full-ioc", "-m", "Draft the spec", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert t_spec["ok"] and t_spec["stage"] == "spec" and t_spec["ready_for_approval"], t_spec
    assert "Fixed spec.md" in t_spec["reply"]

    # Approve spec -> auto-handoff #3 + resets session + advances to plan!
    ap_spec = json.loads(
        run_cli(["approve", "full-ioc", "--by", "Oleg", "--words", "spec ok", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_spec["ok"] and ap_spec["approved_stage"] == "spec" and ap_spec["stage"] == "plan"
    assert ap_spec["handoff"] and ap_spec["handoff"]["handoff_count"] == 3

    # 7. Plan turn -> intentionally cyclic plan.md -> engine runs `plan compile` + auto-repairs -> ready + revision!
    t_plan = json.loads(
        run_cli(["session", "full-ioc", "-m", "Draft the plan", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert t_plan["ok"] and t_plan["stage"] == "plan" and t_plan["ready_for_approval"] and t_plan["revision"], t_plan
    assert "Fixed DAG cycle" in t_plan["reply"]

    # 8. Approve plan with `--run` -> drives autonomous build -> review -> judge -> land -> human-gate!
    ap_plan = json.loads(
        run_cli(["approve", "full-ioc", "--by", "Oleg", "--words", "build it", "--run", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_plan["ok"] and ap_plan["approved_stage"] == "plan" and ap_plan["stage"] == "human-gate", ap_plan
    assert ap_plan["run"] and ap_plan["run"]["outcome"] == "waiting_human"
    assert (tree / "src" / "greet.py").is_file()
    assert (tdir / "guide.md").is_file()

    # 9. `runweld session` on human-gate auto-routes to read-only Manager!
    t_mgr = json.loads(
        run_cli(["session", "full-ioc", "-m", "What changed?", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert t_mgr["ok"] and t_mgr["channel"] == "manager" and "Manager report" in t_mgr["reply"], t_mgr

    # 10. `runweld approve` on human-gate -> accepts -> `finish apply` merges & cleans ephemeral dirs!
    ap_hg = json.loads(
        run_cli(["approve", "full-ioc", "--by", "Oleg", "--words", "ship it", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_hg["ok"] and ap_hg["approved_stage"] == "human-gate" and ap_hg["stage"] == "finish"

    fin = json.loads(run_cli(["finish", "apply", "full-ioc", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert fin["status"] == "merged", fin
    assert (tdir / "briefs").is_dir() and (tdir / "logs").is_dir(), "freshly finished task keeps briefs/ and logs/ under TTL"
    for durable in ("run.toml", "handoff.md", "spec.md", "plan.md", "summary.md", "guide.md", "judge.md", "report.md"):
        assert (tdir / durable).is_file(), f"missing durable file {durable}"

print("ok")
PY
