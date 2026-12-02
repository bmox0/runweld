#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
from base64 import b64decode
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from unittest.mock import patch

sys.path.insert(0, str(Path("test/cli").resolve()))
from v8_helpers import BIN_RUNWELD, clean_env, git_run, make_repo, onboard_repo, run_cli
sys.path.insert(0, str(Path("src").resolve()))
from runweld.state.store import read_task_run_toml
from runweld.ui.evidence import Evidence, load_ui_task
from runweld.ui.snapshot import _read_optional_text


def start_task(repo, task_id):
    args = ["task", "start", task_id, "--goal", "Read recorded evidence",
            "--grill-route", "skip", "--prototype-route", "take", "--json"]
    return Path(json.loads(run_cli(args, cwd=repo, check=True).stdout)["task_dir"])


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp).resolve()
    repo = make_repo(root)
    onboard_repo(repo)
    private = root / "private"
    private.mkdir()
    primary = private / "primary.html"
    primary_html = b"<button>Original demo</button><script>document.body.dataset.started = 'yes'</script>"
    primary.write_bytes(primary_html)
    (private / "other.html").write_text("unregistered", encoding="utf-8")

    task = start_task(repo, "evidence")
    legacy = start_task(repo, "legacy")
    run_cli(["prototype", "start", "evidence"], cwd=repo, check=True)
    run_cli(["prototype", "save", "evidence", "--result", "Prototype recorded", "--artifact", str(primary)],
            cwd=repo, check=True)
    state_path = task / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    tree = repo / state["worktree"]
    path = tree / "src" / "app.py"
    path.write_bytes("# Résumé\r\nprint('first version')\r\n".encode())
    (tree / "sample.bin").write_bytes(b"\0\x80artifact")
    git_run(["add", "sample.bin"], cwd=tree)
    git_run(["commit", "-am", "原文: record reviewed source"], cwd=tree)
    reviewed = git_run(["rev-parse", "HEAD"], cwd=tree)
    path.write_text("print('changed later')\n", encoding="utf-8")
    git_run(["commit", "-am", "change source after review"], cwd=tree)
    current = git_run(["rev-parse", "HEAD"], cwd=tree)
    blob = git_run(["rev-parse", f"{reviewed}:sample.bin"], cwd=tree)
    missing = "0" * len(reviewed)
    expected_patch = subprocess.check_output(["git", "show", "--binary", reviewed], cwd=tree, env=clean_env())

    (task / "artifacts" / "one.html").write_text("<p>One</p>", encoding="utf-8")
    second = task / "artifacts" / "two.html"
    second.write_text("<p>Two</p>", encoding="utf-8")
    (task / "artifacts" / "escape.html").symlink_to(private / "other.html")
    (task / "artifacts" / "escape-dir").symlink_to(private, target_is_directory=True)
    (task / "artifacts" / "cross-task.txt").symlink_to(legacy / "run.toml")
    (task / "artifacts" / "capture.txt").write_text("Captured output\n", encoding="utf-8")
    image = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIW2NgYGD4DwABBAEAK5NUdwAAAABJRU5ErkJggg==")
    (task / "artifacts" / "capture.png").write_bytes(image)
    (task / "spec.md").write_bytes("# 原文\r\n\r\nTexte inchangé.\r\n".encode())
    (task / "notes.md").symlink_to(private / "other.html")
    (task / "briefs").mkdir(exist_ok=True)
    (task / "briefs" / "phase-1.md").write_text("# Build brief\n", encoding="utf-8")
    (task / "briefs" / "judge-cycle-1.md").write_text("# Earlier judge brief\n", encoding="utf-8")
    (task / "briefs" / "round-1.md").write_text("# Round brief\n", encoding="utf-8")
    (task / "judge.md").write_text("# Judge report\n", encoding="utf-8")
    state["plan"]["phases"] = [
        {"n": 1, "title": "Build evidence", "report": {"commits": [reviewed, missing, blob]}},
        {"n": 2, "title": "Missing brief", "report": None},
    ]
    location = str(path) + ":2"
    state["review"]["cycles"] = [
        {"id": 1, "head": current, "checks": [], "fixes": [],
         "results": [
             {"case": 1, "outcome": "passed", "capture": str(task / "artifacts" / "capture.txt")},
             {"case": 2, "outcome": "passed", "capture": str(task / "artifacts" / "capture.png")},
             {"case": 3, "outcome": "passed", "capture": str(legacy / "artifacts" / "capture.png")},
             {"case": 4, "outcome": "passed", "capture": "capture.png"},
             {"case": 5, "outcome": "passed", "capture": str(task / "artifacts" / "missing.png")},
         ],
         "findings": [
             {"id": "D1", "kind": "defect", "where": location, "range": f"{state['base']}..{reviewed}"},
             {"id": "D2", "kind": "defect", "where": "../private/other.html:1", "range": f"{state['base']}..{reviewed}"},
             {"id": "D3", "kind": "defect", "where": "src/app.py:2", "range": f"{state['base']}..{'0' * 40}"},
             {"id": "D4", "kind": "defect", "where": "src/app.py:20", "range": f"{state['base']}..{reviewed}"},
         ]},
        {"id": 2, "head": current, "checks": [], "fixes": [], "results": [],
         "findings": [{"id": "D1", "kind": "defect", "where": "src/app.py:1"}]},
    ]
    state["judge"]["verdicts"] = [{"cycle": 1, "kind": "round"}, {"cycle": 2, "kind": "pass"}]
    state["rounds"] = [{"n": 1, "status": "done", "report": {"commits": [current[:12]]}}]
    state["history"].extend([
        {"stage": "judge", "action": "judge.verdict.round", "detail": "Recorded outcome"},
        {"stage": "build", "action": "build.round.done", "detail": "Round completed"},
    ])
    state["status"], state["stage"] = "merged", "finish"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    git_run(["worktree", "remove", str(tree)], cwd=repo)
    git_run(["branch", "-D", state["branch"]], cwd=repo)

    legacy_state_path = legacy / "state.json"
    legacy_state = json.loads(legacy_state_path.read_text(encoding="utf-8"))
    legacy_state["discovery"]["prototype"]["artifact"] = "legacy.html"
    for key in ("review", "judge", "rounds", "history"):
        legacy_state.pop(key)
    legacy_state_path.write_text(json.dumps(legacy_state), encoding="utf-8")
    (legacy / "artifacts" / "legacy.html").write_text("<p>Legacy prototype</p>", encoding="utf-8")
    (legacy / "artifacts" / "capture.png").write_bytes(image)

    def check_open_file(path, read):
        # Trace ordinary fixture reads without changing or replacing either file or directory.
        opened = []
        checked = []
        real_open, real_fstat = os.open, os.fstat

        def track_open(name, flags, *, dir_fd=None):
            fd = real_open(name, flags, dir_fd=dir_fd)
            opened.append((name, flags, dir_fd, fd))
            return fd

        def track_fstat(fd):
            checked.append(fd)
            return real_fstat(fd)

        with patch.object(os, "open", side_effect=track_open), patch.object(os, "fstat", side_effect=track_fstat):
            assert read()
        assert [name for name, _, _, _ in opened] == list(path.parts), (
            "D3 [ui#read-only-live-state] read each component through an open parent", path, opened)
        for parent, child in zip(opened, opened[1:]):
            assert child[2] == parent[3] and parent[1] & os.O_DIRECTORY and parent[1] & os.O_NOFOLLOW
        assert opened[-1][1] & os.O_NOFOLLOW and opened[-1][3] in checked

    check_open_file(second, lambda: Evidence({}, second).read(repo))
    check_open_file(task / "spec.md", lambda: _read_optional_text(task / "spec.md"))
    check_open_file(task / "run.toml", lambda: read_task_run_toml(task, direct=True))
    check_open_file(state_path, lambda: load_ui_task(task))

    # A sibling symlink must not become another task with its own evidence.
    (task.parent / "2026-01-01-alias").symlink_to(task, target_is_directory=True)
    tools = root / "tools"
    tools.mkdir()
    launch_log = root / "launch.log"
    editor_log = root / "editor.log"
    patch_copy = root / "editor.patch"
    diff_log = root / "diff.log"

    def tool(name, script):
        path = tools / name
        path.write_text("#!/bin/sh\nset -eu\n" + script, encoding="utf-8")
        path.chmod(0o755)
        return path

    editor = tool("recording editor", 'printf "%s\\n" "$@" > "$EDITOR_LOG"\ncp "$2" "$PATCH_COPY"\n')
    tool("open", 'printf "%s\\n" "$@" > "$LAUNCH_LOG"\n'
         '[ "$1:$2:$3:$4" = "-na:Ghostty:--args:-e" ]\nshift 4\n'
         '[ ! -e "$LAUNCH_LOG.fail" ]\nexec "$@"\n')
    diff_helper = tool("diff-helper", 'touch "$DIFF_LOG"\nprintf "external diff output\\n"\n')
    git_run(["config", "core.editor", f"~/tools/{shlex.quote(editor.name)} 'literal argument'"], cwd=repo)
    git_run(["config", "diff.evidence.textconv", str(diff_helper)], cwd=repo)
    git_run(["config", "diff.evidence.cachetextconv", "true"], cwd=repo)
    (repo / ".git" / "info" / "attributes").write_text("src/app.py diff=evidence\n", encoding="utf-8")
    env = clean_env({"PATH": str(tools) + os.pathsep + os.environ["PATH"], "LAUNCH_LOG": str(launch_log),
                     "EDITOR_LOG": str(editor_log), "PATCH_COPY": str(patch_copy), "TMPDIR": str(repo),
                     "DIFF_LOG": str(diff_log), "GIT_EXTERNAL_DIFF": str(diff_helper), "HOME": str(root)})
    env.pop("GIT_EDITOR", None)
    before = {p: p.read_bytes() for p in (state_path, legacy_state_path, primary, repo / ".git" / "index")}
    status_before = git_run(["--no-optional-locks", "status", "--porcelain"], cwd=repo)
    refs_before = git_run(["show-ref"], cwd=repo)
    proc = subprocess.Popen([str(BIN_RUNWELD), "ui", "--no-open"], cwd=repo,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    editor_path = None
    try:
        address = proc.stdout.readline().strip().split()[-1]
        assert address.startswith("http://127.0.0.1:"), address

        def request(path, data=None, headers=None):
            try:
                with urlopen(Request(address + path, data=data, headers=headers or {}), timeout=5) as response:
                    return response.status, response.headers, response.read()
            except HTTPError as error:
                return error.code, error.headers, error.read()

        def fetch(item_id, task_id="evidence", **query):
            return request("/api/evidence?" + urlencode({"task": task_id, "id": item_id, **query}))

        def tasks():
            status, _, body = request("/api/state")
            assert status == 200
            return {t["id"]: t for t in json.loads(body)["tasks"]}

        indexed = tasks()
        selected = indexed["evidence"]
        assert "evidence" in selected, "[ui#stage-evidence] polling indexes stage artifacts"
        assert set(indexed) == {"evidence", "legacy"}, "task directory aliases must not be published"
        evidence = selected["evidence"]
        prototypes = {item["name"]: item for item in evidence["prototype"]}
        assert set(prototypes) == {"primary.html", "one.html", "two.html"}
        original = prototypes["primary.html"]
        assert original["primary"] is True and original["type"] == "html"
        assert "<button>" not in json.dumps(selected), "new artifact bodies do not ride in the poll"
        assert selected["artifacts"]["notes_md"] is None
        assert indexed["legacy"]["review"]["cycles"] == []
        assert indexed["legacy"]["judge"]["verdicts"] == []
        legacy_proto = next(i for i in indexed["legacy"]["evidence"]["prototype"] if i.get("primary"))
        assert legacy_proto["name"] == "legacy.html"
        assert json.loads(fetch(legacy_proto["id"], "legacy")[2])["text"] == "<p>Legacy prototype</p>"

        assert {i["name"] for i in evidence["plan"]} == {"run.toml", "plan.md", "summary.md"}
        build = {i["name"]: i for i in evidence["build"]}
        assert build["phase-1.md"]["available"] is True
        assert build["phase-2.md"]["available"] is False
        assert any(i["name"] == "judge-cycle-1.md" for i in evidence["judge"])
        assert any(i["name"] == "round-1.md" for i in evidence["rounds"])
        assert any(i["name"] == "capture.txt" for i in evidence["review"])
        assert not any(i["name"] == "other.html" for i in evidence["review"])
        capture = next(i for i in evidence["review"] if i["name"] == "capture.png")
        captures = selected["review"]["cycles"][0]["results"]
        capture_ids = [r.get("capture_id") for r in captures]
        text_capture = "review:artifacts/capture.txt"
        missing_capture = "review:artifacts/missing.png"
        assert capture_ids == [text_capture, capture["id"], None, capture["id"], missing_capture], (
            "D2 [ui#review-and-acceptance] resolve only the recorded capture", capture_ids)
        assert fetch(text_capture)[0] == 200
        assert fetch(missing_capture, view="image")[0] == 404
        code, headers, body = fetch(capture["id"], view="image")
        assert code == 200 and headers.get_content_type() == "image/png" and body == image
        spec = next(i for i in evidence["spec"] if i["name"] == "spec.md")
        assert json.loads(fetch(spec["id"])[2])["text"] == "# 原文\r\n\r\nTexte inchangé.\r\n"
        code, _, body = fetch(build["phase-2.md"]["id"])
        assert code == 404 and "unavailable" in json.loads(body)["message"].lower()

        # Both iframe and standalone consumers use the same isolated response.
        code, headers, body = fetch(original["id"], view="preview")
        assert code == 200 and body == primary_html
        assert headers.get_content_type() == "text/html"
        policy = headers["Content-Security-Policy"]
        assert "sandbox allow-scripts" in policy.split("; ")
        assert "default-src 'none'" in policy.split("; ")
        assert "script-src 'unsafe-inline'" in policy.split("; ")
        assert "form-action 'none'" in policy.split("; ")
        assert "allow-same-origin" not in policy
        assert fetch(spec["id"], view="preview")[0] == 404
        assert fetch(original["id"], "legacy", view="preview")[0] == 404
        assert fetch(str(private / "other.html"), view="preview")[0] == 404
        assert fetch("prototype:artifacts/escape.html", view="preview")[0] == 404
        assert fetch(original["id"], "alias", view="preview")[0] == 404
        assert fetch("../private/other.html")[0] == 404
        assert fetch(original["id"], "bad/task")[0] == 404
        assert request("/api/evidence", data=b"{}")[0] == 405

        # [ui#review-and-acceptance] A cycle's current head must not replace the finding's own revision.
        assert len(selected["review"]["cycles"]) == 2
        assert len(selected["judge"]["verdicts"]) == 2
        assert selected["rounds"][0]["n"] == 1
        assert [i["action"] for i in selected["history"][:2]] == ["build.round.done", "judge.verdict.round"]
        assert selected["stage_history"]["rounds"] == [0]
        assert selected["stage_history"]["judge"] == [1]
        sources = {(i["cycle"], i["finding"]): i for i in evidence["review"] if i["type"] == "source"}
        assert (1, "D2") not in sources
        assert fetch(sources[1, "D3"]["id"])[0] == 404
        assert fetch(sources[1, "D4"]["id"])[0] == 404
        code, _, body = fetch(sources[1, "D1"]["id"])
        assert code == 200
        found = json.loads(body)
        assert (found["name"], found["line"], found["revision"]) == ("src/app.py", 2, reviewed)
        assert found["text"] == "# Résumé\r\nprint('first version')\r\n"
        assert json.loads(fetch(sources[2, "D1"]["id"])[2])["text"] == "print('changed later')\n"

        def commit_url(sha=reviewed, task_id="evidence", *, editor=False, **query):
            return ("/api/commit/editor" if editor else "/api/commit") + "?" + urlencode(
                {"task": task_id, "sha": sha, **query})

        # [ui#commit-inspection] Reading and downloading show the same Git bytes after cleanup.
        code, headers, body = request(commit_url())
        assert code == 200 and body == expected_patch, "the recorded commit's patch must match Git"
        assert headers.get_content_type() == "text/plain" and headers["X-Content-Type-Options"] == "nosniff"
        assert "原文: record reviewed source".encode() in body and b"GIT binary patch" in body
        code, headers, body = request(commit_url(view="download"))
        assert code == 200 and body == expected_patch
        assert headers["Content-Disposition"] == f'attachment; filename="{reviewed}.patch"'
        assert request(commit_url(current[:12]))[0] == 200, "round reports can record a short commit ID"
        for url in (commit_url(missing), commit_url(blob), commit_url(task_id="legacy"),
                    commit_url(current), commit_url("HEAD"), commit_url(view="html")):
            code, _, body = request(url)
            assert code == 404 and "unavailable" in json.loads(body)["message"].lower(), url

        # [ui#commit-inspection] Only an explicit same-origin POST can launch the recording editor.
        origin = {"Origin": address}
        editor_url = commit_url(editor=True)
        assert "frame-ancestors 'none'" in request("/")[1]["Content-Security-Policy"]
        assert request(editor_url)[0] == 404
        assert request(commit_url(), data=b"", headers=origin)[0] == 405
        assert request("/api/state", data=b"", headers=origin)[0] == 405
        assert request(editor_url, data=b"")[0] == 403
        for blocked_origin in ("null", "https://example.invalid", address + "/"):
            assert request(editor_url, data=b"", headers={"Origin": blocked_origin})[0] == 403
        assert request(editor_url, data=b"", headers={**origin, "Host": "localhost"})[0] == 403
        assert request(commit_url(task_id="legacy", editor=True), data=b"", headers=origin)[0] == 404
        assert request(commit_url(missing, editor=True), data=b"", headers=origin)[0] == 404
        assert not launch_log.exists() and not editor_log.exists() and not diff_log.exists()

        code, _, body = request(editor_url, data=b"", headers=origin)
        if sys.platform == "darwin":
            assert code == 204 and not body, ("D9 [ui#commit-inspection] home-relative editor launches", code, body)
            arg, recorded_path = editor_log.read_text().splitlines()
            editor_path = Path(recorded_path).resolve()
            assert arg == "literal argument" and not editor_path.is_relative_to(repo)
            assert editor_path.suffix == ".patch" and editor_path.read_bytes() == expected_patch
            assert patch_copy.read_bytes() == expected_patch
            launch_failure = launch_log.with_suffix(".log.fail")
            launch_failure.touch()
            status, _, failed = request(editor_url, data=b"", headers=origin)
            assert status == 503 and "Download the patch" in json.loads(failed)["message"]
            launch_failure.unlink()
            launch_log.unlink()
            git_run(["config", "core.editor", str(tools / "missing-editor")], cwd=repo)
            code, _, body = request(editor_url, data=b"", headers=origin)
            assert not launch_log.exists(), "an unavailable executable must not start a terminal"
        assert code == 503 and "Download the patch" in json.loads(body)["message"]
        assert request(commit_url(view="download"))[2] == expected_patch
        assert not diff_log.exists(), "reading a patch must never run a configured diff helper"

        second.unlink()
        assert fetch(prototypes["two.html"]["id"], view="preview")[0] == 404
        (task / "capture.png").write_bytes(image)
        (task / "artifacts" / "capture.png").unlink()
        after_capture_removal = tasks()["evidence"]["review"]["cycles"][0]["results"]
        assert after_capture_removal[3]["capture_id"] == capture["id"], "a legacy capture keeps its original identity"
        assert fetch(capture["id"], view="image")[0] == 404
        assert {p: p.read_bytes() for p in before} == before
        assert git_run(["--no-optional-locks", "status", "--porcelain"], cwd=repo) == status_before
        assert git_run(["show-ref"], cwd=repo) == refs_before
    finally:
        proc.terminate()
        assert proc.wait(timeout=5) == 0, proc.stderr.read()
    assert editor_path is None or not editor_path.exists(), "temporary patches are removed on shutdown"

print("ok")
PY
