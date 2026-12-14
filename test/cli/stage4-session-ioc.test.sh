#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
from contextlib import ExitStack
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


# Pure IoC fake Agy runner (handles Engine spec/plan drafting + auto-repair + RO judge — ZERO `runweld` CLI calls!)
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

        if (
            "Handoff Synthesis" in prompt
            or "Task Manager" in prompt
            or "**Current stage:** `clarify`" in prompt
            or "**Current stage:** `prototype`" in prompt
        ):
            raise AssertionError(f"Removed/non-LLM prompt must not be invoked: {prompt[:200]}")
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
        elif "failed validation" in prompt:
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
        elif "**Current stage:** `spec`" in prompt:
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower()
            assert "Default Hello" in prompt and "reject uppercase mode" in prompt, "spec stage must receive deterministic handoff.md!"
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
            reply = "```json\n" + json.dumps(payload) + "\n```"
        elif "**Current stage:** `plan`" in prompt:
            assert "Required Output Format" in prompt and "runweld cli" not in prompt.lower()
            assert "Default Hello" in prompt and "reject uppercase mode" in prompt, "plan stage must receive deterministic handoff.md!"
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
            reply = "```json\n" + json.dumps(payload) + "\n```"
        else:
            raise AssertionError(f"Unexpected Agy prompt: {prompt[:200]}")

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
        "commits_shaped": False,
    }
    if "failed validation" in prompt:
        assert "history_note" in prompt, prompt
        payload["history_note"] = "Keep the greeting implementation and published spec in separate commits."
    reply = "```json\n" + json.dumps(payload) + "\n```"
else:
    reply = "ok"

print(json.dumps({"type": "text", "sessionID": "oc-1", "part": {"text": reply}}), flush=True)
print(json.dumps({"type": "step_finish", "sessionID": "oc-1", "part": {"tokens": {"input": 30, "output": 10}}}), flush=True)
'''


with tempfile.TemporaryDirectory() as td, ExitStack() as cleanup:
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
    cleanup.callback(run_cli, ["daemon", "stop"], cwd=repo, state_dir=sdir, check=True)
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
    write_project_file(pref, eff)

    started = json.loads(
        run_cli(["task", "start", "full-ioc", "--goal", "Add greeting helper", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    tree, tdir = Path(started["worktree"]), Path(started["task_dir"])

    # 1. Native-agent Clarify via durable CLI (ZERO nested LLM calls!)
    run_cli(["clarify", "start", "full-ioc", "--json"], cwd=tree, state_dir=sdir, check=True)
    g1 = json.loads(
        run_cli(
            [
                "clarify", "save", "full-ioc",
                "--question", "Should greeting default to 'Hello' and support uppercase mode?",
                "--answer", "Default Hello; reject uppercase mode as unnecessary complexity",
                "--result", "Default Hello; reject uppercase mode",
                "--json",
            ],
            cwd=tree, state_dir=sdir, check=True,
        ).stdout
    )
    assert g1["questions"] == [] and len(g1["qa"]) == 1, g1
    assert "Default Hello" in g1["qa"][0]["answer"] and "reject uppercase mode" in g1["qa"][0]["answer"], g1

    # 2. Manual mid-clarify deterministic `runweld handoff` -> writes handoff.md with ZERO LLM call!
    ho = json.loads(
        run_cli(["handoff", "full-ioc", "--summary", "Default Hello; reject uppercase mode", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ho["ok"] and ho["handoff_count"] == 1, ho
    assert (tdir / "handoff.md").is_file()
    ho_text = (tdir / "handoff.md").read_text(encoding="utf-8")
    assert "Default Hello" in ho_text and "reject uppercase mode" in ho_text, ho_text
    assert not (tdir / ".agy-session-counter").exists(), "clarify & handoff must NOT spawn an LLM"

    # 3. Approve clarify (--no-auto) -> deterministic auto-handoff #2 + advances to prototype!
    ap_clarify = json.loads(
        run_cli(["approve", "full-ioc", "--by", "Oleg", "--words", "clarify done", "--no-auto", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_clarify["ok"] and ap_clarify["approved_stage"] == "clarify" and ap_clarify["stage"] == "prototype", ap_clarify
    assert ap_clarify["handoff"] and ap_clarify["handoff"]["handoff_count"] == 2, ap_clarify
    assert not (tdir / ".agy-session-counter").exists(), "clarify approval handoff must remain deterministic"

    # 4. Skip prototype (--no-auto to exercise explicit `runweld run` on spec below) -> advances to spec!
    sk_proto = json.loads(
        run_cli(["skip", "full-ioc", "--reason", "Simple helper", "--no-auto", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert sk_proto["ok"] and sk_proto["skipped_stage"] == "prototype" and sk_proto["stage"] == "spec", sk_proto

    # 5. Engine `spec` drafting via `runweld run` -> fake Agy writes invalid spec.md first -> engine auto-repairs -> spec-approval!
    r_spec = json.loads(
        run_cli(["run", "full-ioc", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert r_spec["ok"] and r_spec["outcome"] == "waiting_human" and r_spec["stage"] == "spec", r_spec
    assert r_spec["checkpoint"] == "spec-approval", r_spec
    assert "Why:" in (tdir / "spec.md").read_text(encoding="utf-8")
    resumed_entries = (tdir / ".agy-resumed-log").read_text(encoding="utf-8").splitlines()
    assert resumed_entries == ["new:agy-s-1", "resume:agy-s-1"], resumed_entries

    # 6. Approve spec (--no-auto) -> deterministic auto-handoff #3 + resets session + advances to plan!
    ap_spec = json.loads(
        run_cli(["approve", "full-ioc", "--by", "Oleg", "--words", "spec ok", "--no-auto", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_spec["ok"] and ap_spec["approved_stage"] == "spec" and ap_spec["stage"] == "plan", ap_spec
    assert ap_spec["handoff"] and ap_spec["handoff"]["handoff_count"] == 3, ap_spec
    ho_after_spec = (tdir / "handoff.md").read_text(encoding="utf-8")
    assert "Default Hello" in ho_after_spec and "reject uppercase mode" in ho_after_spec, ho_after_spec

    # 7. Engine `plan` drafting via `runweld run` -> fake Agy writes cyclic plan.md first -> engine auto-repairs DAG -> plan-approval!
    r_plan = json.loads(
        run_cli(["run", "full-ioc", *rbins, "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert r_plan["ok"] and r_plan["outcome"] == "waiting_human" and r_plan["stage"] == "plan", r_plan
    assert r_plan["checkpoint"] == "plan-approval" and r_plan.get("revision"), r_plan
    plan_rev = r_plan["revision"]
    assert "Phase 1: Greeting module" in (tdir / "plan.md").read_text(encoding="utf-8")
    resumed_entries = (tdir / ".agy-resumed-log").read_text(encoding="utf-8").splitlines()
    assert resumed_entries[-2:] == ["new:agy-s-2", "resume:agy-s-2"], resumed_entries

    # 8. Approve plan (revision-bound!) -> drives Implementer (OpenCode) -> Reviewer (Codex RO) -> Judge (Agy RO) -> Lander (OpenCode) -> human-gate!
    ap_plan = json.loads(
        run_cli(
            ["approve", "full-ioc", "--revision", plan_rev, "--by", "Oleg", "--words", "build it", *rbins, "--json"],
            cwd=tree, state_dir=sdir, check=True,
        ).stdout
    )
    assert ap_plan["ok"] and ap_plan["approved_stage"] == "plan" and ap_plan["stage"] == "human-gate", ap_plan
    assert ap_plan["run"] and ap_plan["run"]["outcome"] == "waiting_human", ap_plan
    assert (tree / "src" / "greet.py").is_file()
    assert (tdir / "guide.md").is_file()
    task, state = db.get_task(pref.id, "full-ioc")
    landing = [a for a in db.list_attempts(task.pk) if a["role"] == "lander"]
    assert [a["status"] for a in landing] == ["failed", "done"], landing
    assert "history_note" in landing[0]["error"] and not landing[0]["applied_at"], landing
    assert landing[1]["applied_at"], landing
    assert state["judge"]["land"]["recorded"]["summary"] == "Keep the greeting implementation and published spec in separate commits."

    # 9. `runweld next full-ioc --details --json` on human-gate exposes complete durable resume context!
    nxt_hg = json.loads(
        run_cli(["next", "full-ioc", "--details", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert nxt_hg["stage"] == "human-gate" and nxt_hg["goal"] == "Add greeting helper", nxt_hg
    ctx_hg = nxt_hg.get("context") or {}
    assert "Default Hello" in (ctx_hg.get("handoff_md") or "") and "reject uppercase mode" in (ctx_hg.get("handoff_md") or ""), ctx_hg
    assert (ctx_hg.get("discovery") or {}).get("clarify", {}).get("qa"), ctx_hg
    hg_rev = ctx_hg.get("human_gate_revision")
    assert hg_rev, ctx_hg

    # 10. `runweld approve` on human-gate (revision-bound!) -> accepts -> `finish apply` merges & retains durable files!
    ap_hg = json.loads(
        run_cli(["approve", "full-ioc", "--revision", hg_rev, "--by", "Oleg", "--words", "ship it", "--json"], cwd=tree, state_dir=sdir, check=True).stdout
    )
    assert ap_hg["ok"] and ap_hg["approved_stage"] == "human-gate" and ap_hg["stage"] == "finish", ap_hg

    fin = json.loads(run_cli(["finish", "apply", "full-ioc", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
    assert fin["status"] == "merged", fin
    assert (tdir / "briefs").is_dir() and (tdir / "logs").is_dir(), "freshly finished task keeps briefs/ and logs/ under TTL"
    for durable in ("run.toml", "handoff.md", "spec.md", "plan.md", "summary.md", "guide.md", "judge.md", "report.md"):
        assert (tdir / durable).is_file(), f"missing durable file {durable}"

print("ok")
PY
