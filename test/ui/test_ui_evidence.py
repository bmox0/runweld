from base64 import b64decode
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from runweld.state.store import mutate_state, read_task_run_toml, resolve_task_ref
from runweld.ui.evidence import Evidence
from runweld.ui.snapshot import _read_optional_text
from cli_helpers import (
    BIN_RUNWELD,
    clean_env,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

JS_SCRIPT = """import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const dashboard = readFileSync('src/runweld/ui/dashboard.html', 'utf8');
const loadSource = dashboard.slice(dashboard.indexOf('        function loadSelectedEvidence()'),
  dashboard.indexOf('        watch([() => rawTask.value?.uid, activePage]'));
const ref = value => ({ value });
const activePage = ref('workspace');
const rawTask = ref({ uid: 'a', id: 'a', project_key: 'p' });
const selectedEvidence = ref(null);
const evidenceFailure = ref('');
const stageArtifactList = ref(null);
const evidenceModalItem = ref(null);
const briefModalData = ref(null);
const document = { hidden: false };
const restoreArtifactFocus = () => {};
let evidenceRequest;
let reply;
const fetch = async () => reply;
const load = eval('(' + loadSource.trim() + ')');
const evidence = { review: [{ id: 'capture' }] };
reply = new Response(JSON.stringify({ evidence }), { headers: { ETag: '"capture"' } });
await load();
const good = selectedEvidence.value;
assert.deepEqual(good.evidence, evidence);

reply = new Response('', { status: 503 });
await load();
assert.equal(evidenceFailure.value, 'a', 'ui#bounded-observation flags stale evidence after a failed refresh');
assert.ok(good.at, 'the evidence refresh records its own successful time');
assert.equal(selectedEvidence.value.at, good.at);
assert.deepEqual(selectedEvidence.value.evidence, evidence);

rawTask.value = { uid: 'b', id: 'b', project_key: 'p' };
await load();
assert.equal(evidenceFailure.value, 'b', 'a failure belongs to the newly selected task');
assert.equal(selectedEvidence.value.uid, 'a', 'the previous catalog stays bound to its own task');
reply = new Response(JSON.stringify({ evidence: {} }));
await load();
assert.equal(selectedEvidence.value.uid, 'b');
assert.equal(evidenceFailure.value, '');

reply = new Response('', { status: 503 });
await load();
assert.equal(evidenceFailure.value, 'b');
reply = new Response(null, { status: 304 });
await load();
assert.equal(evidenceFailure.value, '', 'a successful revalidation clears the warning');
"""


def start_task(repo, task_id, sdir):
    args = ["task", "start", task_id, "--goal", "Read recorded evidence", "--json"]
    started = json.loads(run_cli(args, cwd=repo, state_dir=sdir, check=True).stdout)
    complete_clarify(task_id, result="Inspect the evidence and its recorded revision.", cwd=repo, state_dir=sdir)
    return Path(started["task_dir"])


class UiEvidenceTests(unittest.TestCase):
    def test_ui_evidence_api_and_security(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sdir = init_state_env(root)
            repo = make_repo(root)
            onboard_repo(repo, state_dir=sdir)
            project_key = "work/project"

            private = root / "private"
            private.mkdir()
            primary = private / "primary.html"
            primary_html = b"<button>Original demo</button><script>document.body.dataset.started = 'yes'</script>"
            primary.write_bytes(primary_html)
            (private / "other.html").write_text("unregistered", encoding="utf-8")

            task = start_task(repo, "evidence", sdir)
            legacy = start_task(repo, "legacy", sdir)
            run_cli(["prototype", "start", "evidence"], cwd=repo, state_dir=sdir, check=True)
            run_cli(["prototype", "save", "evidence", "--result", "Prototype recorded", "--artifact", str(primary)],
                    cwd=repo, state_dir=sdir, check=True)

            tref = resolve_task_ref(cwd=repo, task_id="evidence")
            legacy_ref = resolve_task_ref(cwd=repo, task_id="legacy")
            tree = tref.worktree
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
            step_path = task / "artifacts" / "review" / "interaction.txt"
            step_path.parent.mkdir()
            step_path.write_text("Interaction evidence\n", encoding="utf-8")
            image = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIW2NgYGD4DwABBAEAK5NUdwAAAABJRU5ErkJggg==")
            (task / "artifacts" / "capture.png").write_bytes(image)
            for name in ("scratch", "browser-final", "review-1/profile-001", "phase-4/combined/node_modules"):
                scratch = task / "artifacts" / name
                scratch.mkdir(parents=True)
                (scratch / "unpublished.txt").touch()
            (task / "artifacts" / "phase-4" / "combined" / "package.json").write_text("{}")
            explicit_scratch_capture = task / "artifacts" / "browser-final" / "recorded.png"
            explicit_scratch_capture.write_bytes(image)
            (task / "spec.md").write_bytes("# 原文\r\n\r\nTexte inchangé.\r\n".encode())
            (task / "notes.md").symlink_to(private / "other.html")
            (task / "briefs").mkdir(exist_ok=True)
            (task / "briefs" / "phase-1.md").write_text("# Build brief\n", encoding="utf-8")
            (task / "briefs" / "judge-cycle-1.md").write_text("# Earlier judge brief\n", encoding="utf-8")
            (task / "briefs" / "round-1.md").write_text("# Round brief\n", encoding="utf-8")
            (task / "judge.md").write_text("# Judge report\n", encoding="utf-8")

            location = str(path) + ":2"
            with mutate_state(tref) as state:
                state["plan"]["phases"] = [
                    {"n": 1, "title": "Build evidence", "report": {"commits": [reviewed, missing, blob]}},
                    {"n": 2, "title": "Missing brief", "report": None},
                ]
                state["review"]["cycles"] = [
                    {"id": 1, "head": current, "checks": [], "fixes": [],
                     "results": [
                         {"id": "cycle-1-case-1-attempt-1", "case": 1, "head": current, "outcome": "failed",
                          "capture": str(task / "artifacts" / "capture.txt"), "steps": [
                              {"step": "interaction-1", "outcome": "failed", "detail": "The response did not arrive.",
                               "capture": str(step_path)},
                          ]},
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
                    {"id": 2, "head": current, "checks": [], "fixes": [], "results": [
                         {"id": "cycle-2-case-1-attempt-2", "retry_of": "cycle-1-case-1-attempt-1",
                          "case": 1, "head": current, "outcome": "passed", "steps": [
                              {"step": "interaction-1", "outcome": "passed", "capture": str(task / "artifacts" / "capture.png")},
                              {"step": "interaction-2", "outcome": "passed", "capture": str(explicit_scratch_capture)},
                          ]},
                     ],
                     "findings": [{"id": "D1", "kind": "defect", "where": "src/app.py:1"}]},
                ]
                state["judge"]["verdicts"] = [{"cycle": 1, "kind": "round"}, {"cycle": 2, "kind": "pass"}]
                state["rounds"] = [{"n": 1, "status": "done", "report": {"commits": [current[:12]]}}]
                state["history"].extend([
                    {"stage": "judge", "action": "judge.verdict.round", "detail": "Recorded outcome"},
                    {"stage": "build", "action": "build.round.done", "detail": "Round completed"},
                ])
                state["status"], state["stage"] = "merged", "finish"
                branch_to_delete = state["branch"]

            git_run(["worktree", "remove", str(tree)], cwd=repo)
            git_run(["branch", "-D", branch_to_delete], cwd=repo)

            with mutate_state(legacy_ref) as legacy_state:
                legacy_state["discovery"]["prototype"]["artifact"] = "legacy.html"
                for key in ("review", "judge", "rounds", "history"):
                    legacy_state.pop(key)
            (legacy / "artifacts" / "legacy.html").write_text("<p>Legacy prototype</p>", encoding="utf-8")
            (legacy / "artifacts" / "capture.png").write_bytes(image)

            def check_open_file(target_path, read):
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
                assert [name for name, _, _, _ in opened] == list(target_path.parts), (
                    "D3 [ui#read-only-live-state] read each component through an open parent", target_path, opened)
                for parent, child in zip(opened, opened[1:], strict=False):
                    assert child[2] == parent[3] and parent[1] & os.O_DIRECTORY and parent[1] & os.O_NOFOLLOW
                assert opened[-1][1] & os.O_NOFOLLOW and opened[-1][3] in checked

            check_open_file(second, lambda: Evidence({}, second).read(repo))
            check_open_file(task / "spec.md", lambda: _read_optional_text(task / "spec.md"))
            check_open_file(task / "run.toml", lambda: read_task_run_toml(task, direct=True))

            # A sibling symlink in tasks/ must not become another task with its own evidence.
            (task.parent / "2026-01-01-alias").symlink_to(task, target_is_directory=True)
            tools = root / "tools"
            tools.mkdir()
            diff_log = root / "diff.log"

            def tool(name, script):
                p = tools / name
                p.write_text("#!/bin/sh\nset -eu\n" + script, encoding="utf-8")
                p.chmod(0o755)
                return p

            diff_helper = tool("diff-helper", 'touch "$DIFF_LOG"\nprintf "external diff output\\n"\n')
            git_run(["config", "diff.evidence.textconv", str(diff_helper)], cwd=repo)
            git_run(["config", "diff.evidence.cachetextconv", "true"], cwd=repo)
            (repo / ".git" / "info" / "attributes").write_text("src/app.py diff=evidence\n", encoding="utf-8")
            env = clean_env({
                "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                "TMPDIR": str(repo),
                "DIFF_LOG": str(diff_log),
                "GIT_EXTERNAL_DIFF": str(diff_helper),
                "HOME": str(root),
            }, state_dir=sdir)
            before = {p: p.read_bytes() for p in (primary, repo / ".git" / "index")}
            status_before = git_run(["--no-optional-locks", "status", "--porcelain"], cwd=repo)
            refs_before = git_run(["show-ref"], cwd=repo)
            proc = subprocess.Popen([str(BIN_RUNWELD), "ui", "serve", "--port", "0"], cwd=root,
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                address = proc.stdout.readline().strip().split()[-1]
                assert address.startswith("http://127.0.0.1:"), address

                def request(req_path, data=None, headers=None):
                    try:
                        with urlopen(Request(address + req_path, data=data, headers=headers or {}), timeout=5) as response:
                            return response.status, response.headers, response.read()
                    except HTTPError as error:
                        return error.code, error.headers, error.read()

                def fetch(item_id, task_id="evidence", project=project_key, **query):
                    params = {"task": task_id, "id": item_id, **query}
                    if project is not None:
                        params["project"] = project
                    return request("/api/evidence?" + urlencode(params))

                def tasks():
                    status, _, body = request("/api/state")
                    assert status == 200
                    proj = next(p for p in json.loads(body)["projects"] if p["key"] == project_key)
                    return {t["id"]: t for t in proj["tasks"]}

                def catalog(task_id="evidence", headers=None):
                    status, received, body = request(
                        "/api/task/evidence?" + urlencode({"project": project_key, "task": task_id}), headers=headers,
                    )
                    assert status in (200, 304)
                    return (json.loads(body)["evidence"] if body else None), received

                indexed = tasks()
                selected = indexed["evidence"]
                assert "evidence" not in selected, "ui#bounded-observation discovers only the selected task's evidence"
                assert set(indexed) == {"evidence", "legacy"}, "task directory aliases must not be published"
                evidence, evidence_headers = catalog()
                assert catalog(headers={"If-None-Match": evidence_headers["ETag"]})[0] is None
                assert not {"unpublished.txt", "package.json"}.intersection(
                    item["name"] for stage in evidence.values() for item in stage
                )
                explicit = next(item for item in evidence["review"] if item["name"] == "recorded.png")
                assert fetch(explicit["id"], view="image")[2] == image
                prototypes = {item["name"]: item for item in evidence["prototype"]}
                assert set(prototypes) == {"primary.html", "one.html", "two.html"}
                original = prototypes["primary.html"]
                assert original["primary"] is True and original["type"] == "html"
                assert "<button>" not in json.dumps(selected)
                assert selected["artifacts"]["notes_md"] is None
                assert indexed["legacy"]["review"]["cycles"] == []
                assert indexed["legacy"]["judge"]["verdicts"] == []
                legacy_proto = next(i for i in catalog("legacy")[0]["prototype"] if i.get("primary"))
                assert legacy_proto["name"] == "legacy.html"
                assert json.loads(fetch(legacy_proto["id"], "legacy")[2])["text"] == "<p>Legacy prototype</p>"

                assert {i["name"] for i in evidence["plan"]} == {"run.toml", "spec.md", "plan.md", "summary.md"}
                build = {i["name"]: i for i in evidence["build"]}
                assert build["phase-1.md"]["available"] is True
                assert build["phase-2.md"]["available"] is False
                assert any(i["name"] == "judge-cycle-1.md" for i in evidence["judge"])
                assert any(i["name"] == "round-1.md" for i in evidence["rounds"])
                assert any(i["name"] == "capture.txt" for i in evidence["review"])
                assert not any(i["name"] == "other.html" for i in evidence["review"])
                capture = next(i for i in evidence["review"] if i["name"] == "capture.png")
                (task / "artifacts" / "capture.png").write_bytes(image + b"updated")
                updated_index, _ = catalog(headers={"If-None-Match": evidence_headers["ETag"]})
                updated_capture = next(i for i in updated_index["review"] if i["id"] == capture["id"])
                assert updated_capture["version"] != capture["version"]
                assert fetch(capture["id"], view="image")[2] == image + b"updated"
                (task / "artifacts" / "capture.png").write_bytes(image)
                captures = selected["review"]["cycles"][0]["results"]
                capture_ids = [r.get("capture_id") for r in captures]
                text_capture = "review:artifacts/capture.txt"
                missing_capture = "review:artifacts/missing.png"
                assert capture_ids == [text_capture, capture["id"], None, capture["id"], missing_capture]
                failed = captures[0]
                step, = failed["steps"]
                assert step.get("capture_id") == "review:artifacts/review/interaction.txt", step
                assert step["outcome"] == "failed" and step["detail"] == "The response did not arrive."
                assert json.loads(fetch(step["capture_id"])[2])["text"] == "Interaction evidence\n"
                retry = selected["review"]["cycles"][1]["results"][0]
                assert retry["retry_of"] == failed["id"] and retry["head"] == failed["head"] == current
                assert retry["steps"][0]["capture_id"] == capture["id"]
                assert fetch(text_capture)[0] == 200
                assert fetch(missing_capture, view="image")[0] == 404
                code, headers, body = fetch(capture["id"], view="image")
                assert code == 200 and headers.get_content_type() == "image/png" and body == image
                spec = next(i for i in evidence["plan"] if i["name"] == "spec.md")
                assert json.loads(fetch(spec["id"])[2])["text"] == "# 原文\r\n\r\nTexte inchangé.\r\n"
                code, _, body = fetch(build["phase-2.md"]["id"])
                assert code == 404 and "unavailable" in json.loads(body)["message"].lower()

                code, headers, body = fetch(original["id"], view="preview")
                assert code == 200 and body == primary_html
                assert headers.get_content_type() == "text/html"
                policy = headers["Content-Security-Policy"]
                assert "sandbox allow-scripts" in policy.split("; ")
                assert "default-src 'none'" in policy.split("; ")
                assert "allow-same-origin" not in policy
                assert fetch(spec["id"], view="preview")[0] == 404
                assert fetch(original["id"], "legacy", view="preview")[0] == 404
                assert fetch(original["id"], "evidence", project="work/missing", view="preview")[0] == 404
                assert fetch(str(private / "other.html"), view="preview")[0] == 404
                assert fetch("prototype:artifacts/escape.html", view="preview")[0] == 404
                assert fetch(original["id"], "alias", view="preview")[0] == 404
                assert fetch("../private/other.html")[0] == 404
                assert request("/api/evidence", data=b"{}")[0] == 405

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

                def commit_url(sha=reviewed, task_id="evidence", project=project_key, **query):
                    params = {"project": project, "task": task_id, "sha": sha, **query}
                    return "/api/commit?" + urlencode(params)

                code, headers, body = request(commit_url())
                assert code == 200 and body == expected_patch
                assert headers.get_content_type() == "text/plain" and headers["X-Content-Type-Options"] == "nosniff"
                assert "原文: record reviewed source".encode() in body and b"GIT binary patch" in body
                code, headers, body = request(commit_url(view="download"))
                assert code == 200 and body == expected_patch
                assert headers["Content-Disposition"] == f'attachment; filename="{reviewed}.patch"'
                assert request(commit_url(current[:12]))[0] == 200
                for url in (commit_url(missing), commit_url(blob), commit_url(task_id="legacy"),
                            commit_url(project="work/missing"), commit_url(current), commit_url("HEAD"), commit_url(view="html")):
                    code, _, body = request(url)
                    assert code == 404 and "unavailable" in json.loads(body)["message"].lower(), url

                origin = {"Origin": address}
                assert "frame-ancestors 'none'" in request("/")[1]["Content-Security-Policy"]
                assert request(commit_url(), data=b"", headers=origin)[0] == 405
                assert request("/api/state", data=b"", headers=origin)[0] == 405
                assert request(commit_url(view="download"))[2] == expected_patch
                assert not diff_log.exists()

                second.unlink()
                assert fetch(prototypes["two.html"]["id"], view="preview")[0] == 404
                (task / "capture.png").write_bytes(image)
                (task / "artifacts" / "capture.png").unlink()
                after_capture_removal = tasks()["evidence"]["review"]["cycles"][0]["results"]
                assert after_capture_removal[3]["capture_id"] == capture["id"]
                assert fetch(capture["id"], view="image")[0] == 404
                assert {p: p.read_bytes() for p in before} == before
                assert git_run(["--no-optional-locks", "status", "--porcelain"], cwd=repo) == status_before
                assert git_run(["show-ref"], cwd=repo) == refs_before

                # New pipeline evidence: staged `imported/*`, immutable `revisions/<rev>/*`,
                # `briefs/scout-*.md`, `handoff.md`, logic prototypes, and strict symlink/host-path rejection.
                extra_task = json.loads(
                    run_cli(["task", "start", "pipeline-ev", "--goal", "Pipeline UI evidence", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                etdir = Path(extra_task["task_dir"])
                etree = Path(extra_task["worktree"])
                (etdir / "imported").mkdir(parents=True, exist_ok=True)
                (etdir / "imported" / "plan.md").write_text("# Imported External Notes\n\nDo the work.\n", encoding="utf-8")
                (etdir / "imported" / "spec.md").write_text("# Imported Spec\n", encoding="utf-8")
                (etdir / "imported" / "summary.md").write_text("Imported summary.\n", encoding="utf-8")
                (etdir / "imported" / "escape.md").symlink_to(private / "other.html")
                (etdir / "revisions" / "rev001a").mkdir(parents=True, exist_ok=True)
                (etdir / "revisions" / "rev001a" / "plan.md").write_text("# Approved Plan v1\n", encoding="utf-8")
                (etdir / "revisions" / "rev001a" / "summary.md").write_text("Approved summary v1.\n", encoding="utf-8")
                (etdir / "revisions" / "rev001a" / "final-report.json").write_text('{"never":"indexed"}\n', encoding="utf-8")
                (etdir / "revisions" / "badlink").symlink_to(private)
                (etdir / "briefs").mkdir(parents=True, exist_ok=True)
                (etdir / "briefs" / "scout-auth.md").write_text("# Scout auth findings\n", encoding="utf-8")
                (etdir / "handoff.md").write_text("# Durable handoff\n", encoding="utf-8")
                (etdir / "artifacts").mkdir(parents=True, exist_ok=True)
                logic_proto = etdir / "artifacts" / "state-machine.md"
                logic_proto.write_text("# Logic Prototype\n\nStates: A -> B\n", encoding="utf-8")

                eref = resolve_task_ref(cwd=etree, task_id="pipeline-ev")
                with mutate_state(eref) as est:
                    est["discovery"]["prototype"]["artifact"] = str(logic_proto)
                    est["plan"]["qa"] = [{"question": "Cache TTL?", "answer": "60s"}]
                    est["plan"]["questions"] = [{"question": "Keep v1 endpoint?", "context": "Legacy clients", "options": ["Keep", "Drop"]}]
                    est["plan"]["imported"] = {
                        "source_name": "external-notes.md",
                        "plan_file": str(etdir / "imported" / "plan.md"),
                        "spec_file": str(etdir / "imported" / "spec.md"),
                        "summary_file": str(etdir / "imported" / "summary.md"),
                        "format_compliant": False,
                        "at": "2026-12-17T08:00:00Z",
                        "processed": False,
                    }
                    est["plan"]["revisions"] = [
                        {
                            "revision": "rev001a",
                            "at": "2026-12-17T08:05:00Z",
                            "by": "Oleg",
                            "planner_executor": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                            "path": str(etdir / "revisions" / "rev001a"),
                        }
                    ]

                time.sleep(2.05)
                extra_snap = tasks()["pipeline-ev"]
                # Snapshot sanitizes host paths in `plan.imported` and `plan.revisions` and exposes `plan.qa`!
                assert extra_snap["plan"]["qa"] == [{"question": "Cache TTL?", "answer": "60s"}], extra_snap["plan"]
                assert extra_snap["plan"]["imported"] == {
                    "source_name": "external-notes.md",
                    "format_compliant": False,
                    "at": "2026-12-17T08:00:00Z",
                    "processed": False,
                    "has_spec": True,
                    "has_summary": True,
                }, extra_snap["plan"]["imported"]
                assert extra_snap["plan"]["revisions"] == [
                    {
                        "revision": "rev001a",
                        "at": "2026-12-17T08:05:00Z",
                        "by": "Oleg",
                        "planner_executor": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                    }
                ], extra_snap["plan"]["revisions"]
                assert str(etdir) not in json.dumps(extra_snap["plan"]), extra_snap["plan"]

                extra_catalog, _ = catalog("pipeline-ev")
                plan_ev = {i["id"]: i for i in extra_catalog["plan"]}
                assert "plan:imported/plan.md" in plan_ev and "plan:imported/spec.md" in plan_ev and "plan:imported/summary.md" in plan_ev, plan_ev
                assert "plan:imported/escape.md" not in plan_ev
                assert "plan:revisions/rev001a/plan.md" in plan_ev and "plan:revisions/rev001a/summary.md" in plan_ev
                assert "plan:revisions/rev001a/final-report.json" not in plan_ev
                assert not any("badlink" in k for k in plan_ev)
                assert "plan:briefs/scout-auth.md" in plan_ev and "plan:handoff.md" in plan_ev

                # Evidence API serves imported/revision/scout/handoff/logic-prototype safely and blocks preview on non-HTML
                assert json.loads(fetch("plan:imported/plan.md", "pipeline-ev")[2])["text"] == "# Imported External Notes\n\nDo the work.\n"
                assert json.loads(fetch("plan:revisions/rev001a/plan.md", "pipeline-ev")[2])["text"] == "# Approved Plan v1\n"
                assert json.loads(fetch("plan:briefs/scout-auth.md", "pipeline-ev")[2])["text"] == "# Scout auth findings\n"
                assert json.loads(fetch("plan:handoff.md", "pipeline-ev")[2])["text"] == "# Durable handoff\n"
                assert fetch("plan:imported/escape.md", "pipeline-ev")[0] == 404
                assert fetch("plan:revisions/badlink/other.html", "pipeline-ev")[0] == 404

                proto_ev = {i["name"]: i for i in extra_catalog["prototype"]}
                assert "state-machine.md" in proto_ev and proto_ev["state-machine.md"]["primary"] is True and proto_ev["state-machine.md"]["type"] == "markdown", proto_ev
                assert json.loads(fetch(proto_ev["state-machine.md"]["id"], "pipeline-ev")[2])["text"] == "# Logic Prototype\n\nStates: A -> B\n"
                assert fetch(proto_ev["state-machine.md"]["id"], "pipeline-ev", view="preview")[0] == 404

                # Verified landed stack (`base..verified.head`) exposes ordered `landed_commits` and authorizes `/api/commit`
                # for every commit in the stack while rejecting unrecorded SHAs (e.g. `base` or an unrelated commit).
                (etree / "src" / "landed1.py").write_text("VALUE = 1\n", encoding="utf-8")
                git_run(["add", "src/landed1.py"], cwd=etree)
                git_run(["commit", "-m", "feat: first landed stack commit"], cwd=etree)
                landed_c1 = git_run(["rev-parse", "HEAD"], cwd=etree)

                (etree / "src" / "landed2.py").write_text("VALUE = 2\n", encoding="utf-8")
                git_run(["add", "src/landed2.py"], cwd=etree)
                git_run(["commit", "-m", "feat: second landed stack commit"], cwd=etree)
                landed_c2 = git_run(["rev-parse", "HEAD"], cwd=etree)

                # Create an unrelated commit on a separate orphan/temp commit in repo so it exists in git objects but not in base..verified.head
                with mutate_state(eref) as est:
                    base_sha_ev = est["base"]
                    est["judge"]["land"]["verified"] = {"head": landed_c2}

                time.sleep(2.05)
                landed_snap = tasks()["pipeline-ev"]
                assert landed_snap["landed_commits"] == [
                    {"sha": landed_c1, "short_sha": landed_c1[:12], "subject": "feat: first landed stack commit"},
                    {"sha": landed_c2, "short_sha": landed_c2[:12], "subject": "feat: second landed stack commit"},
                ], landed_snap["landed_commits"]

                # Both intermediate and tip commits of the verified landed stack are authorized via `/api/commit` (full & short SHA)
                for sha_to_check, expected_subj in (
                    (landed_c1, b"feat: first landed stack commit"),
                    (landed_c1[:12], b"feat: first landed stack commit"),
                    (landed_c2, b"feat: second landed stack commit"),
                    (landed_c2[:12], b"feat: second landed stack commit"),
                ):
                    c_code, _c_hdrs, c_body = request(commit_url(sha=sha_to_check, task_id="pipeline-ev"))
                    assert c_code == 200 and expected_subj in c_body, (sha_to_check, c_code)

                # Unrecorded SHAs (`base`, another task's commit `reviewed`, or missing SHA) MUST remain rejected with 404
                for bad_sha in (base_sha_ev, reviewed, missing):
                    b_code, _b_hdrs, _b_body = request(commit_url(sha=bad_sha, task_id="pipeline-ev"))
                    assert b_code == 404, (bad_sha, b_code)
            finally:
                proc.terminate()
                assert proc.wait(timeout=5) == 0, proc.stderr.read()

    def test_dashboard_load_selected_evidence_js(self):
        subprocess.run(
            ["node", "--input-type=module"],
            input=JS_SCRIPT,
            cwd=REPO_ROOT,
            check=True,
            text=True,
            capture_output=True,
        )


if __name__ == "__main__":
    unittest.main()
