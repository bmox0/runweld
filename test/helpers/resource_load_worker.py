"""Fake Codex and shell check used only by the isolated combined load test."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


@contextmanager
def work(root, kind, name):
    def log(event):
        with (root / "worker-events.jsonl").open("a") as stream:
            stream.write(json.dumps([kind, name, event, time.monotonic()]) + "\n")

    log("start")
    try:
        yield
    finally:
        log("end")


def wait_for_gate(path):
    deadline = time.monotonic() + 60
    while not path.exists():
        assert time.monotonic() < deadline, f"Fixture gate expired: {path}"
        time.sleep(0.05)


def check(root, name):
    with work(root, "checks", name):
        wait_for_gate(root / "release-checks")
        time.sleep(0.12)


def codex(root):
    prompt = sys.stdin.read()
    task = Path(os.environ["RUNWELD_TASK_PATH"])
    phase = re.search(r"^# Implementer Brief .* · Phase (\d+):", prompt)
    role = f"phase-{phase[1]}" if phase else prompt.splitlines()[0]
    with work(root, "agents", f"{task.name}/{role}"):
        if phase:
            wait_for_gate(task / "release-agents")
            path = Path("src") / f"phase-{phase[1]}.txt"
            path.write_text(f"Fixture phase {phase[1]}\n")
            with (root / "commit.lock").open("a") as lock:
                # The phase worktrees may share a Git index.
                fcntl.flock(lock, fcntl.LOCK_EX)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                                "-c", "core.hooksPath=/dev/null", "add", str(path)], check=True)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                                "-c", "core.hooksPath=/dev/null", "commit", "--only", str(path),
                                "-m", f"Write {path.name}"], check=True, stdout=subprocess.DEVNULL)
                commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["test", "-f", str(path)], check=True)
            result = {"status": "done", "became": f"Wrote {path}", "commits": [commit],
                      "checks": {f"test -f {path}": "passed"}}
        elif prompt.startswith("# Reviewer Brief"):
            reqs = re.findall(r"^- `((?:done|spec):[^`]+)`", prompt, re.M)
            result = {
                "summary": "Fixture review complete.",
                "findings": [],
                "coverage": [{"req": r, "status": "verified", "evidence": "Checked in fixture"} for r in reqs],
            }
        elif prompt.startswith("# Judge Brief"):
            result = {"verdict": "question", "predicted": "pass", "report": "Owner decision.",
                      "question": "Accept the fixture?"}
        else:
            raise AssertionError(prompt[:150])
        output = json.dumps(result)
        if "-o" in sys.argv:
            Path(sys.argv[sys.argv.index("-o") + 1]).write_text(output)
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": output}}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["check"]:
        check(Path(sys.argv[2]), sys.argv[3])
    else:
        codex(Path(__file__).parent)
