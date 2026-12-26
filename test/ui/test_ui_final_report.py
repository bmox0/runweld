import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request

from runweld.core.final_report import (
    FINAL_REPORT_FILENAME,
    assemble_final_report,
    validate_final_report,
)
from runweld.state import db
from runweld.state.store import mutate_state, resolve_task_ref
from cli_helpers import BIN_RUNWELD, clean_env, git_run, init_state_env, make_repo, onboard_repo, run_cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def http_req(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, data: bytes | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def make_png_bytes(tag: bytes) -> bytes:
    # Valid 1x1 PNG header + chunks with extra comment bytes so payload is visibly large
    base = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIW2NgYGD4DwABBAEAK5NUdwAAAABJRU5ErkJggg=="
    )
    return base + b"\x00" * 12000 + tag


def make_sample_facts(goal: str, *, outcome: str = "merged", stage: str = "finish", sha: str | None = None,
                      by: str | None = None, reason: str | None = None, request_url: str | None = None) -> dict:
    commits = [{"sha": sha, "subject": "feat: implement report reader", "phase_id": 1}] if sha else []
    phases = [{"id": 1, "title": "Build UI", "status": "done", "summary": "Wired report view", "commits": [sha] if sha else []}] if outcome == "merged" else []
    integration = {
        "outcome": outcome,
        "at": "2026-12-16T02:14:00Z",
        "stage": stage,
        "mode": "no-ff" if outcome == "merged" else None,
        "target": "main" if outcome == "merged" else None,
        "branch": "runweld/sample",
        "merge_sha": sha if outcome == "merged" else None,
        "merge_sha_known": bool(sha and outcome == "merged"),
        "request_url": request_url,
        "cleanup_status": "completed" if outcome == "merged" else "not_applicable",
        "cleanup_pending": [],
        "by": by,
        "reason": reason,
    }
    return {
        "goal": goal,
        "phases": phases,
        "commits": commits,
        "decisions": [
            {"question": "How to load reports?", "answer": "Lazy per-task endpoint", "why": "Keep polling small", "source": "plan"}
        ],
        "rounds": [],
        "commands": [
            {"command": "scripts/check", "in_full": True, "in_required": True, "status": "passed", "exit_code": 0, "detail": "ok"},
            {"command": "scripts/test", "in_full": True, "in_required": True, "status": "passed", "exit_code": 0, "detail": "ok"},
        ],
        "done_cases": [
            {"id": "1", "label": "Render report in Finish", "status": "passed", "detail": "Verified", "attachment_unavailable": False, "attachment_note": None},
            {"id": "2", "label": "Missing capture flagged", "status": "passed", "detail": "Capture missing", "attachment_unavailable": True, "attachment_note": "File vanished"},
            {"id": "3", "label": "Remote device check", "status": "not_reached", "detail": "No remote phone attached", "attachment_unavailable": False, "attachment_note": None},
        ],
        "limitations": [
            {"kind": "unreached_case", "title": "Case #3 not reached", "detail": "No remote phone attached", "source": "3"}
        ],
        "integration": integration,
        "stats": {
            "elapsed_seconds": 2294.0,
            "agent_seconds": 702.0,
            "tokens": {"input": 162400, "cached": 118900, "output": 52400, "total": 214800},
            "counts": {"phases": 1, "cycles": 2, "rounds": 1, "attempts": 5},
            "models": ["primary: gemini-4-pro", "secondary: gemini-4-flash"],
        },
    }


def make_candidate(cid: str, name: str, raw: bytes | None, *, source_case: str | None = "1",
                   unavailable_reason: str | None = None, kind: str = "final") -> dict:
    if raw is None:
        return {
            "id": cid,
            "name": name,
            "kind": kind,
            "status": "unavailable",
            "source_case": source_case,
            "unavailable_reason": unavailable_reason or "Capture file missing before snapshot",
            "mime_type": None,
            "size_bytes": None,
            "sha256": None,
            "data_base64": None,
        }
    return {
        "id": cid,
        "name": name,
        "kind": kind,
        "status": "available",
        "source_case": source_case,
        "unavailable_reason": None,
        "mime_type": "image/png",
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "data_base64": base64.b64encode(raw).decode("ascii"),
    }


class UiFinalReportTests(unittest.TestCase):
    def test_ui_final_report_api_and_dashboard_vm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            sdir = init_state_env(root)
            repo = make_repo(root, "project")
            onboard_repo(repo, factory_name="work", slug="project", state_dir=sdir)
            project_key = "work/project"

            def start_task(task_id: str, goal: str, *, title: str | None = None):
                args = ["task", "start", task_id, "--goal", goal]
                if title is not None:
                    args.extend(["--title", title])
                args.append("--json")
                out = json.loads(
                    run_cli(args, cwd=repo, state_dir=sdir, check=True).stdout
                )
                return resolve_task_ref(cwd=repo, task_id=task_id), Path(out["task_dir"]), Path(out["worktree"])

            # Task A: merged with ready image-heavy final report + report.md + recorded commit
            tref_a, tdir_a, tree_a = start_task(
                "report-a",
                "Ship portable Finish report <img src=x onerror=alert(1)>",
                title="Portable Finish report reader",
            )
            (tree_a / "src" / "spec_applied.py").write_text("print('spec')\n", encoding="utf-8")
            git_run(["add", "src/spec_applied.py"], cwd=tree_a)
            git_run(["commit", "-m", "docs(spec): apply spec for report-a"], cwd=tree_a)
            spec_applied_sha = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            (tree_a / "src" / "nontip.py").write_text("print('nontip')\n", encoding="utf-8")
            git_run(["add", "src/nontip.py"], cwd=tree_a)
            git_run(["commit", "-m", "feat: non-tip rewritten commit"], cwd=tree_a)
            nontip_sha = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            (tree_a / "src" / "a.py").write_text("print('a')\n", encoding="utf-8")
            git_run(["add", "src/a.py"], cwd=tree_a)
            git_run(["commit", "-m", "feat: add report-a"], cwd=tree_a)
            sha_a = git_run(["rev-parse", "HEAD"], cwd=tree_a)
            (repo / "src" / "unrecorded.py").write_text("print('unrecorded')\n", encoding="utf-8")
            git_run(["add", "src/unrecorded.py"], cwd=repo)
            git_run(["commit", "-m", "chore: unrelated unrecorded commit"], cwd=repo)
            unrecorded_sha = git_run(["rev-parse", "HEAD"], cwd=repo)
            (tdir_a / "report.md").write_text("# Technical Report A\n\nPreserved for Retro.\n", encoding="utf-8")
            with mutate_state(tref_a) as st:
                st["status"] = "merged"
                st["stage"] = "finish"
                st["spec"]["applied_commit"] = spec_applied_sha
                st["plan"]["phases"] = [{"n": 1, "title": "Build UI", "status": "done", "report": {"commits": [sha_a], "became": "Wired UI"}}]
                st["finish"]["merged_at"] = "2026-12-16T02:14:00Z"
                st["finish"]["merged_commit"] = sha_a
                st["finish"]["request_url"] = "https://github.com/example/runweld/pull/142"
                st["outcome"] = {"by": "Oleg", "at": "2026-12-16T02:14:00Z", "reason": "Merged"}

            png_a = make_png_bytes(b"REPORT_A_UNIQUE_MARKER")
            b64_a = base64.b64encode(png_a).decode("ascii")
            facts_a = make_sample_facts(
                "Ship portable Finish report <img src=x onerror=alert(1)>",
                outcome="merged",
                stage="finish",
                sha=sha_a,
                request_url="https://github.com/example/runweld/pull/142",
            )
            facts_a["title"] = "Portable Finish report reader"
            facts_a["commits"] = [
                {"sha": spec_applied_sha, "subject": "docs(spec): apply spec for report-a", "phase_id": None, "round_id": None},
                {"sha": nontip_sha, "subject": "feat: non-tip rewritten commit", "phase_id": None, "round_id": 1},
                {"sha": sha_a, "subject": "feat: add report-a", "phase_id": 1, "round_id": None},
            ]
            cands_a = [
                make_candidate("shot-1", "case-1-dark.png", png_a, source_case="1"),
                make_candidate("shot-2", "case-2-missing.png", None, source_case="2", unavailable_reason="Capture missing at snapshot time"),
            ]
            narr_a = {
                "summary": "Shipped the lazy Finish report reader with inline screenshots and safe rendering.",
                "scope_note": "Scoped to local read-only Finish.",
                "changes_narrative": "Added metadata-only polling and lazy per-task report loading.",
                "screenshots": [
                    {"id": "shot-1", "caption": "Desktop Finish view <script>alert(1)</script>"},
                    {"id": "shot-2", "caption": "Missing optional capture"},
                ],
                "screenshots_note": None,
                "decisions_and_rounds_narrative": "Kept /api/state lightweight and loaded blobs lazily.",
                "limitations_summary": "Case #3 was not reached on a physical phone.",
                "caveats": [],
            }
            doc_a = assemble_final_report(
                task_id="report-a",
                project=project_key,
                recorded_facts=facts_a,
                candidates=cands_a,
                narrative=narr_a,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T02:15:00Z",
                error=None,
            )
            assert validate_final_report(doc_a) == []
            (tdir_a / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_a), encoding="utf-8")
            db.upsert_final_report_record(
                tref_a.pk,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T02:15:00Z",
                error=None,
                generation_id="gen-a-1",
                requested_at="2026-12-16T02:14:05Z",
                recorded_facts=facts_a,
            )

            # Task B: merged with a second image-heavy ready report
            tref_b, tdir_b, _ = start_task("report-b", "Second heavy report")
            with mutate_state(tref_b) as st:
                st["status"] = "merged"
                st["stage"] = "finish"
                st["finish"]["merged_at"] = "2026-12-16T02:20:00Z"
            png_b = make_png_bytes(b"REPORT_B_UNIQUE_MARKER")
            b64_b = base64.b64encode(png_b).decode("ascii")
            facts_b = make_sample_facts("Second heavy report", outcome="merged", stage="finish", sha=None)
            cands_b = [make_candidate("shot-b1", "case-1-b.png", png_b, source_case="1")]
            narr_b = {**narr_a, "summary": "Second task report ready.", "screenshots": [{"id": "shot-b1", "caption": "Task B screenshot"}]}
            doc_b = assemble_final_report(
                task_id="report-b",
                project=project_key,
                recorded_facts=facts_b,
                candidates=cands_b,
                narrative=narr_b,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T02:21:00Z",
                error=None,
            )
            (tdir_b / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_b), encoding="utf-8")
            db.upsert_final_report_record(
                tref_b.pk,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T02:21:00Z",
                error=None,
                generation_id="gen-b-1",
                requested_at="2026-12-16T02:20:05Z",
                recorded_facts=facts_b,
            )

            # Task C: symlink escape attempt pointing to Task A's final-report.json
            _, tdir_c, _ = start_task("report-symlink", "Symlink escape")
            (tdir_c / FINAL_REPORT_FILENAME).symlink_to(tdir_a / FINAL_REPORT_FILENAME)

            # Task D: swapped cross-task file (regular file whose task_id is report-a)
            _, tdir_d, _ = start_task("report-swapped", "Cross-task swapped JSON")
            (tdir_d / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_a), encoding="utf-8")

            # Task E: early cancellation at prototype with deterministic ready report
            tref_e, tdir_e, _ = start_task("early-cancel", "Cancelled at Prototype")
            with mutate_state(tref_e) as st:
                st["status"] = "cancelled"
                st["stage"] = "prototype"
                st["outcome"] = {"by": "Oleg", "at": "2026-12-16T01:58:00Z", "reason": "Scope changed"}
            facts_e = make_sample_facts(
                "Cancelled at Prototype",
                outcome="cancelled",
                stage="prototype",
                by="Oleg",
                reason="Scope changed",
            )
            facts_e["title"] = "Cancelled at Prototype"
            facts_e["decisions"] = []
            facts_e["rounds"] = []
            facts_e["done_cases"] = []
            facts_e["limitations"] = []
            narr_e = {
                "summary": "Task early-cancel was cancelled at Prototype by Oleg: Scope changed.",
                "scope_note": None,
                "changes_narrative": "No implementation phases or commits were recorded before cancellation.",
                "screenshots": [],
                "screenshots_note": None,
                "decisions_and_rounds_narrative": None,
                "limitations_summary": None,
                "caveats": [],
            }
            doc_e = assemble_final_report(
                task_id="early-cancel",
                project=project_key,
                recorded_facts=facts_e,
                candidates=[],
                narrative=narr_e,
                status="ready",
                revision=1,
                mode="deterministic",
                generated_at="2026-12-16T01:58:01Z",
                error=None,
            )
            assert validate_final_report(doc_e) == []
            (tdir_e / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_e), encoding="utf-8")
            db.upsert_final_report_record(
                tref_e.pk,
                status="ready",
                revision=1,
                mode="deterministic",
                generated_at="2026-12-16T01:58:01Z",
                error=None,
                generation_id="",
                requested_at="2026-12-16T01:58:00Z",
                recorded_facts=facts_e,
            )

            # Task F: failed report after merge
            tref_f, tdir_f, _ = start_task("report-failed", "Merged but reporter failed")
            with mutate_state(tref_f) as st:
                st["status"] = "merged"
                st["stage"] = "finish"
                st["finish"]["merged_at"] = "2026-12-16T02:25:00Z"
            facts_f = make_sample_facts("Merged but reporter failed", outcome="merged", stage="finish", sha=None)
            doc_f = assemble_final_report(
                task_id="report-failed",
                project=project_key,
                recorded_facts=facts_f,
                candidates=[],
                narrative=None,
                status="failed",
                revision=1,
                mode=None,
                generated_at=None,
                error="Reporter timed out after 120s",
            )
            (tdir_f / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_f), encoding="utf-8")
            db.upsert_final_report_record(
                tref_f.pk,
                status="failed",
                revision=1,
                mode=None,
                generated_at=None,
                error="Reporter timed out after 120s",
                generation_id="gen-f-1",
                requested_at="2026-12-16T02:25:05Z",
                recorded_facts=facts_f,
            )

            # Task G: legacy completed task with no final-report.json
            tref_g, _, _ = start_task("legacy-done", "Legacy closed task")
            with mutate_state(tref_g) as st:
                st["status"] = "completed"
                st["stage"] = "finish"
                st["outcome"] = {"by": "Oleg", "at": "2026-12-15T10:00:00Z", "reason": "Done before final reports"}

            # Start read-only UI server
            proc = subprocess.Popen(
                [str(BIN_RUNWELD), "ui", "serve", "--port", "0"],
                cwd=str(root),
                env=clean_env({}, state_dir=sdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline().strip()
                m = re.search(r"(http://127\.0\.0\.1:\d+)", line)
                assert m, f"expected loopback URL, got {line!r}"
                base_url = m.group(1)

                # 1. GET /api/state exposes only lightweight metadata, never report bodies or base64 blobs
                st, _hdrs, raw_state = http_req(f"{base_url}/api/state")
                assert st == 200
                state_text = raw_state.decode("utf-8")
                assert b64_a[:80] not in state_text, "/api/state must never embed base64 image data from report-a"
                assert b64_b[:80] not in state_text, "/api/state must never embed base64 image data from report-b"
                assert "data_base64" not in state_text, "/api/state must never contain data_base64"
                assert "recorded_facts" not in state_text, "/api/state must never contain recorded_facts"
                assert "Shipped the lazy Finish report reader" not in state_text, "/api/state must never contain report body prose"

                state_json = json.loads(state_text)
                tasks_by_id = {t["id"]: t for p in state_json["projects"] for t in p["tasks"]}
                assert tasks_by_id["report-a"]["title"] == "Portable Finish report reader"
                assert tasks_by_id["report-b"]["title"] == "Second heavy report"
                assert tasks_by_id["early-cancel"]["title"] == "Cancelled at Prototype"

                meta_a = tasks_by_id["report-a"]["final_report"]
                assert isinstance(meta_a, dict)
                assert meta_a["status"] == "ready"
                assert meta_a["revision"] == 1
                assert meta_a["mode"] == "agent"
                assert meta_a["available"] is True
                assert "sections" not in meta_a and "recorded_facts" not in meta_a

                # Generic evidence previews must never expose final-report.json
                catalog_status, _, catalog_body = http_req(f"{base_url}/api/task/evidence?project=work%2Fproject&task=report-a")
                assert catalog_status == 200
                evidence = json.loads(catalog_body)["evidence"]
                for stage_files in evidence.values():
                    assert all(f["name"] != FINAL_REPORT_FILENAME for f in stage_files)
                # report.md IS still exposed in finish evidence for Retro
                assert any(f["name"] == "report.md" for f in evidence["finish"])

                meta_f = tasks_by_id["report-failed"]["final_report"]
                assert meta_f["status"] == "failed" and "timed out" in (meta_f["error"] or "")

                assert tasks_by_id["legacy-done"]["final_report"] is None

                # 2. GET /api/task/final-report serves task-scoped report lazily
                q_a = urllib.parse.urlencode({"project": project_key, "task": "report-a"})
                st_r, _hdrs_r, body_r = http_req(f"{base_url}/api/task/final-report?{q_a}")
                assert st_r == 200, f"expected 200 for report-a, got {st_r}: {body_r!r}"
                rep_a = json.loads(body_r)
                assert rep_a["task_id"] == "report-a"
                assert rep_a["status"] == "ready"
                assert len(rep_a["sections"]) == 9
                assert rep_a["sections"][3]["items"][0]["data_base64"] == b64_a

                # HEAD works with empty body
                st_h, _hdrs_h, body_h = http_req(f"{base_url}/api/task/final-report?{q_a}", method="HEAD")
                assert st_h == 200 and body_h == b""

                # Reject writes (405 + Allow: GET, HEAD)
                for method in ("POST", "PUT", "PATCH", "DELETE"):
                    st_m, hdrs_m, _ = http_req(f"{base_url}/api/task/final-report?{q_a}", method=method, data=b"{}")
                    assert st_m == 405, f"expected 405 for {method}, got {st_m}"
                    allow = next((v for k, v in hdrs_m.items() if k.lower() == "allow"), "")
                    assert "GET" in allow and "HEAD" in allow

                # Reject non-loopback Host
                st_host, _, _ = http_req(f"{base_url}/api/task/final-report?{q_a}", headers={"Host": "evil.example.com"})
                assert st_host == 403

                # Reject symlink escape & cross-task swapped JSON & missing report
                for bad_task in ("report-symlink", "report-swapped", "legacy-done", "nonexistent", "../report-a"):
                    q_bad = urllib.parse.urlencode({"project": project_key, "task": bad_task})
                    st_bad, _, _ = http_req(f"{base_url}/api/task/final-report?{q_bad}")
                    assert st_bad == 404, f"expected 404 for {bad_task}, got {st_bad}"

                # Reads never mutate DB or trigger generation
                assert db.get_final_report_meta(tref_g.pk) is None
                assert db.get_final_report_meta(tref_a.pk)["revision"] == 1

                # D3: /api/commit must serve spec.applied_commit and non-tip commits recorded in final-report.json
                for recorded_sha, marker in (
                    (spec_applied_sha, b"spec_applied.py"),
                    (nontip_sha, b"nontip.py"),
                    (sha_a, b"a.py"),
                ):
                    q_c = urllib.parse.urlencode({"project": project_key, "task": "report-a", "sha": recorded_sha})
                    st_c, _, body_c = http_req(f"{base_url}/api/commit?{q_c}")
                    assert st_c == 200, f"expected 200 for recorded commit {recorded_sha}, got {st_c}"
                    assert marker in body_c, f"expected {marker!r} in patch for {recorded_sha}"
                q_unrec = urllib.parse.urlencode({"project": project_key, "task": "report-a", "sha": unrecorded_sha})
                st_unrec, _, _ = http_req(f"{base_url}/api/commit?{q_unrec}")
                assert st_unrec == 404, f"expected 404 for unrecorded commit, got {st_unrec}"

                # 3. Verify `/` serves HTTP 200 English HTML
                st_html, _, html_bytes = http_req(f"{base_url}/")
                assert st_html == 200
                html_text = html_bytes.decode("utf-8")
                assert not re.search(r"[\u0400-\u04ff]", html_text), "ui#english-interface: shipped UI must be English"
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def test_finish_shots_tabs_legacy_kind_and_standalone_commits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            sdir = init_state_env(root)
            repo = make_repo(root, "project")
            onboard_repo(repo, factory_name="work", slug="project", state_dir=sdir)
            project_key = "work/project"

            def start_task(task_id: str, goal: str, *, title: str | None = None):
                args = ["task", "start", task_id, "--goal", goal]
                if title is not None:
                    args.extend(["--title", title])
                args.append("--json")
                out = json.loads(
                    run_cli(args, cwd=repo, state_dir=sdir, check=True).stdout
                )
                return resolve_task_ref(cwd=repo, task_id=task_id), Path(out["task_dir"]), Path(out["worktree"])

            # Task 1: mixed final + prototype screenshots (available and unavailable)
            tref_mix, tdir_mix, tree_mix = start_task("report-mixed", "Mixed final and prototype shots", title="Mixed shots")
            (tree_mix / "src" / "mix.py").write_text("print('mix')\n", encoding="utf-8")
            git_run(["add", "src/mix.py"], cwd=tree_mix)
            git_run(["commit", "-m", "feat: add mixed shots"], cwd=tree_mix)
            sha_mix = git_run(["rev-parse", "HEAD"], cwd=tree_mix)
            with mutate_state(tref_mix) as st:
                st["status"] = "merged"
                st["stage"] = "finish"
                st["finish"]["merged_at"] = "2026-12-26T04:00:00Z"
                st["finish"]["merged_commit"] = sha_mix

            png_final = make_png_bytes(b"FINAL_SHOT_MARKER")
            png_proto = make_png_bytes(b"PROTO_SHOT_MARKER")
            facts_mix = make_sample_facts("Mixed final and prototype shots", outcome="merged", stage="finish", sha=sha_mix)
            cands_mix = [
                make_candidate("shot-1", "final-desktop.png", png_final, source_case="1", kind="final"),
                make_candidate("shot-2", "final-missing.png", None, source_case="2", kind="final", unavailable_reason="Final capture missing"),
                make_candidate("proto-1", "proto-desktop.png", png_proto, source_case=None, kind="prototype"),
                make_candidate("proto-2", "proto-missing.png", None, source_case=None, kind="prototype", unavailable_reason="Prototype file missing"),
            ]
            narr_mix = {
                "summary": "Delivered Finish layout with Final and Proto screenshot tabs.",
                "scope_note": None,
                "changes_narrative": "Promoted Commits and added borderless screenshot tabs.",
                "screenshots": [
                    {"id": "shot-1", "caption": "Final desktop capture"},
                    {"id": "shot-2", "caption": "Missing final capture"},
                    {"id": "proto-1", "caption": "Approved prototype mockup"},
                    {"id": "proto-2", "caption": "Missing prototype mockup"},
                ],
                "screenshots_note": None,
                "decisions_and_rounds_narrative": None,
                "limitations_summary": None,
                "caveats": [],
            }
            doc_mix = assemble_final_report(
                task_id="report-mixed",
                project=project_key,
                recorded_facts=facts_mix,
                candidates=cands_mix,
                narrative=narr_mix,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-26T04:01:00Z",
                error=None,
            )
            assert validate_final_report(doc_mix) == []
            (tdir_mix / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_mix), encoding="utf-8")
            db.upsert_final_report_record(
                tref_mix.pk,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-26T04:01:00Z",
                error=None,
                generation_id="gen-mix-1",
                requested_at="2026-12-26T04:00:05Z",
                recorded_facts=facts_mix,
            )

            # Task 2: legacy report whose screenshot entries omit `kind`
            tref_leg, tdir_leg, _ = start_task("report-legacy-shots", "Legacy shots without kind", title="Legacy shots")
            with mutate_state(tref_leg) as st:
                st["status"] = "merged"
                st["stage"] = "finish"
                st["finish"]["merged_at"] = "2026-12-26T04:05:00Z"
            facts_leg = make_sample_facts("Legacy shots without kind", outcome="merged", stage="finish", sha=None)
            cands_leg = [make_candidate("shot-legacy-1", "legacy-ui.png", png_final, source_case="1", kind="final")]
            narr_leg = {
                **narr_mix,
                "summary": "Legacy report without screenshot kind.",
                "screenshots": [{"id": "shot-legacy-1", "caption": "Legacy final capture"}],
            }
            doc_leg = assemble_final_report(
                task_id="report-legacy-shots",
                project=project_key,
                recorded_facts=facts_leg,
                candidates=cands_leg,
                narrative=narr_leg,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-26T04:06:00Z",
                error=None,
            )
            # Strip `kind` to simulate a legacy report generated before screenshot kind existed
            for item in doc_leg["sections"][3]["items"]:
                item.pop("kind", None)
            assert validate_final_report(doc_leg) == []
            (tdir_leg / FINAL_REPORT_FILENAME).write_text(json.dumps(doc_leg), encoding="utf-8")
            db.upsert_final_report_record(
                tref_leg.pk,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-26T04:06:00Z",
                error=None,
                generation_id="gen-leg-1",
                requested_at="2026-12-26T04:05:05Z",
                recorded_facts=facts_leg,
            )

            proc = subprocess.Popen(
                [str(BIN_RUNWELD), "ui", "serve", "--port", "0"],
                cwd=str(root),
                env=clean_env({}, state_dir=sdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline().strip()
                m = re.search(r"(http://127\.0\.0\.1:\d+)", line)
                assert m, f"expected loopback URL, got {line!r}"
                base_url = m.group(1)

                # Verify mixed report preserves final and prototype kinds over API
                q_mix = urllib.parse.urlencode({"project": project_key, "task": "report-mixed"})
                st_mix, _, body_mix = http_req(f"{base_url}/api/task/final-report?{q_mix}")
                assert st_mix == 200
                rep_mix = json.loads(body_mix)
                shots_mix = rep_mix["sections"][3]["items"]
                assert [s["kind"] for s in shots_mix] == ["final", "final", "prototype", "prototype"]

                # Verify legacy report omitting kind is served cleanly over API
                q_leg = urllib.parse.urlencode({"project": project_key, "task": "report-legacy-shots"})
                st_leg, _, body_leg = http_req(f"{base_url}/api/task/final-report?{q_leg}")
                assert st_leg == 200
                rep_leg = json.loads(body_leg)
                shots_leg = rep_leg["sections"][3]["items"]
                assert len(shots_leg) == 1 and "kind" not in shots_leg[0]

                # Verify dashboard HTML / Finish VM structure
                st_html, _, html_bytes = http_req(f"{base_url}/")
                assert st_html == 200
                html_text = html_bytes.decode("utf-8")
                assert not re.search(r"[\u0400-\u04ff]", html_text), "ui#english-interface: shipped UI must be English"

                # Reactive finishShotsTab state + reset on task switch + computed splits
                assert "const finishShotsTab = ref('final');" in html_text
                assert "finishShotsTab.value = 'final';" in html_text
                assert "const frFinalScreenshots = computed(" in html_text
                assert "const frProtoScreenshots = computed(" in html_text
                assert "s.kind !== 'prototype'" in html_text
                assert "s.kind === 'prototype'" in html_text
                assert "const frProtoGalleryShots = computed(" in html_text

                # No stale "Relevant Screenshots" heading in Finish view
                assert "Relevant Screenshots" not in html_text

                # Desktop Finish layout: standalone Commits section after Build Report + Final/Proto tabs
                desk_start = html_text.index('<div class="fr-desk-cards">')
                mob_start = html_text.index('<div class="fr-mobile">')
                desk_html = html_text[desk_start:mob_start]
                build_idx = desk_html.index('<h2 class="stream-title">Build Report</h2>')
                commits_idx = desk_html.index('<h2 class="stream-title">Commits')
                checks_idx = desk_html.index('<h2 class="stream-title">Checks &amp; Done Cases</h2>')
                final_tab_idx = desk_html.index("Final Shots")
                proto_tab_idx = desk_html.index("Proto Shots")
                assert build_idx < commits_idx < checks_idx < final_tab_idx < proto_tab_idx
                # Build Report section must not embed Commits inside it
                build_sec_end = desk_html.index("</section>", build_idx)
                assert "frCommits" not in desk_html[build_idx:build_sec_end]
                assert "class=\"stream-count\"" in desk_html[commits_idx:checks_idx]
                assert "openReportLightbox(sh, filteredFrShots)" in desk_html
                assert "openReportLightbox(sh, frProtoGalleryShots)" in desk_html

                # Mobile Finish layout: standalone Commits section after Build Report + Final/Proto tabs
                leg_start = html_text.index("<!-- Legacy Finish View")
                mob_html = html_text[mob_start:leg_start]
                m_build_idx = mob_html.index('<h2 class="stream-title">Build Report</h2>')
                m_commits_idx = mob_html.index('<h2 class="stream-title">Commits')
                m_final_tab_idx = mob_html.index("Final Shots")
                m_proto_tab_idx = mob_html.index("Proto Shots")
                assert m_build_idx < m_commits_idx < m_final_tab_idx < m_proto_tab_idx
                m_build_sec_end = mob_html.index("</section>", m_build_idx)
                assert "frCommits" not in mob_html[m_build_idx:m_build_sec_end]
                assert "fr-m-carousel" in mob_html
                assert "openReportLightbox(shot, frFinalAvailableScreenshots)" in mob_html
                assert "openReportLightbox(shot, frProtoAvailableScreenshots)" in mob_html
                m_media = re.search(r"@media \(max-width: 760px\)\s*\{(.*?)\n\}", html_text, re.DOTALL)
                assert m_media is not None, "expected @media (max-width: 760px) block"
                mobile_css = m_media.group(1)
                assert re.search(
                    r"\.topbar-left\s*\{[^}]*flex:\s*1;[^}]*min-width:\s*0;[^}]*overflow:\s*hidden;",
                    mobile_css,
                ), "mobile .topbar-left must constrain flex: 1; min-width: 0; overflow: hidden;"
                assert re.search(
                    r"\.crumbs\s*\{[^}]*min-width:\s*0;[^}]*overflow:\s*hidden;",
                    mobile_css,
                ), "mobile .crumbs must set min-width: 0 and overflow: hidden"
                assert re.search(
                    r"\.crumb-brand-text\s*,\s*\.crumb-factory-seg\s*\{[^}]*display:\s*none;",
                    mobile_css,
                ), "mobile topbar must hide redundant .crumb-brand-text and .crumb-factory-seg"
                assert re.search(
                    r"\.crumb-btn\s*\{[^}]*overflow:\s*hidden;[^}]*text-overflow:\s*ellipsis;[^}]*white-space:\s*nowrap;",
                    mobile_css,
                ), "mobile .crumb-btn must truncate long labels with ellipsis"
                assert re.search(
                    r"\.topbar-right\s*\{[^}]*flex-shrink:\s*0;",
                    mobile_css,
                ), "mobile .topbar-right must keep flex-shrink: 0"
                assert re.search(
                    r"\.crumb-drop-menu\s*\{[^}]*position:\s*fixed;[^}]*top:\s*58px;",
                    mobile_css,
                ), "mobile .crumb-drop-menu must use fixed positioning below the 52px topbar so ancestor overflow: hidden does not clip it"

                # Right telemetry rail stays in normal document flow (single page scroll, no inner scrollbar)
                rail_css = re.search(r"\.telemetry-rail\s*\{([^}]*)\}", html_text)
                assert rail_css is not None, "expected .telemetry-rail CSS rule"
                assert "position: static;" in rail_css.group(1)
                assert "max-height: none;" in rail_css.group(1)
                assert "overflow: visible;" in rail_css.group(1)
                assert "overflow-y: auto" not in rail_css.group(1)
                assert "position: sticky" not in rail_css.group(1)

                # Compact task header omits the redundant .status-strip banner
                assert 'class="status-strip"' not in html_text
                assert "status-strip" not in html_text
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
