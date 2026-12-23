import base64
import hashlib
import json
import os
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
                   unavailable_reason: str | None = None) -> dict:
    if raw is None:
        return {
            "id": cid,
            "name": name,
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

                # 3. Dashboard HTML static & Node VM tests
                st_html, _, html_bytes = http_req(f"{base_url}/")
                assert st_html == 200
                html_text = html_bytes.decode("utf-8")
                assert not re.search(r"[\u0400-\u04ff]", html_text), "ui#english-interface: shipped UI must be English"
                assert "border-radius: 0 10px 10px 0" in html_text, "ui#finish-layout: thick left accents must have 0 10px 10px 0 radius"
                assert "Summary &amp; Original Goal" in html_text or "Summary & Original Goal" in html_text
                assert "/api/task/final-report" in html_text
                # Round 1 Note #1: compact PR / MR: Link ↗ (no raw URL text rendered)
                assert "fr-int-row" in html_text, "Note #1: integration rows must use consistent .fr-int-row layout"
                assert ">Link ↗</a>" in html_text, "Note #1: PR / MR must render compact 'Link ↗' anchor"
                assert "{{ frIntegration.request_url }}" not in html_text, "Note #1: must not render raw long request_url text"
                # Round 1 Note #2: v3 visual parity assertions
                assert 'v-for="p in frPhases"' not in html_text, "Note #2(1): Desktop Build Report must not render extra Phase summary cards"
                assert "frCheckStatusBadges" in html_text, "Note #2(2): Desktop Checks & Done Cases must render summary status badge strip"
                assert "flex: 0 0 88%" in html_text and "margin: 0 -16px" in html_text, "Note #2(3): Mobile carousel must match v3 88% edge-bleed peeking layout"
                assert ".fr-btn {" in html_text and ".fr-btn-ghost {" in html_text, "Note #2(4): Final Report must use v3 subtle rectangular .fr-btn / .fr-btn-ghost styles"
                assert ".tag-warn {" in html_text, "Note #2(4): .tag-warn amber badge style must be defined"
                # Phase 3 desktop 3-column Finish layout & Mobile M1 preservation
                assert '<div class="fr-desk-cards">' in html_text, "ui#finish-layout: Desktop Finish renders inside 3-column .fr-desk-cards"
                desk_block = html_text.split('<div class="fr-desk-cards">', 1)[1].split("<!-- MOBILE: Settled M1 Clean Reader", 1)[0]
                assert '<span class="fr-sec-tag">Build Report' in desk_block, "ui#finish-layout: Desktop Finish renders Build Report heading"
                assert "frPlaceholderText('Build Report')" in desk_block, "ui#finish-layout: Desktop Finish placeholder uses Build Report"
                assert "What Changed" not in desk_block, "ui#finish-layout: Desktop Finish must not render legacy What Changed heading"
                assert "c.round_id != null" in desk_block and "R{{ c.round_id }}" in desk_block, "ui#finish-layout: Desktop Finish commits render R<n> badge"
                assert "Checks &amp; Done Cases" in desk_block, "ui#finish-layout: Desktop Checks & Done Cases sits in center column"
                assert "shot-gallery" in desk_block, "ui#finish-layout: Desktop Relevant Screenshots uses scalable .shot-gallery"
                assert "commit-counts" not in desk_block and "diff-add" not in desk_block, "ui#finish-layout: Desktop Finish commit rows omit +/- line counts"
                finish_rail = html_text.split("<!-- Finish Right Rail:", 1)[1].split("</aside>", 1)[0]
                assert "Integration Outcome" in finish_rail and "Run Statistics" in finish_rail, "ui#finish-layout: Desktop Finish right rail has Integration Outcome and Run Statistics"
                assert finish_rail.index("Integration Outcome") < finish_rail.index("Run Statistics"), "ui#finish-layout: Integration Outcome precedes Run Statistics"
                assert "Checks &amp; Done Cases" not in finish_rail, "ui#finish-layout: Finish right rail stays scroll-free without Checks & Done Cases"
                assert "Open report.md" in finish_rail, "ui#finish-layout: Finish right rail includes Retro link"
                mobile_block = html_text.split("<!-- MOBILE: Settled M1 Clean Reader", 1)[1].split("<!-- Legacy Finish View", 1)[0]
                m_order = [
                    "Summary", "Original Goal", "Build Report", "Relevant Screenshots",
                    "Checks &amp; Done Cases", "Key Decisions &amp; Follow-up Rounds",
                    "Remaining Limitations", "Run Statistics",
                ]
                m_positions = [mobile_block.index(f'<span class="fr-sec-tag">{sec}</span>') for sec in m_order]
                assert m_positions == sorted(m_positions), f"ui#finish-layout: Mobile M1 section order must be preserved, got {m_positions}"
                assert "frPlaceholderText('Build Report')" in mobile_block, "ui#finish-layout: Mobile Finish placeholder uses Build Report"
                assert "What Changed" not in mobile_block, "ui#finish-layout: Mobile Finish must not render legacy What Changed heading"
                assert "c.round_id != null" in mobile_block and "R{{ c.round_id }}" in mobile_block, "ui#finish-layout: Mobile Finish commits render R<n> badge"
                # Markdown rendering across Desktop Finish and Mobile M1 Clean Reader prose slots (keeping commands/branches literal)
                for label, block in (("desktop", desk_block), ("mobile", mobile_block)):
                    assert "renderMarkdown(frSections.summary.text)" in block, f"{label}: Summary must render Markdown"
                    assert "renderMarkdown(frGoalOriginal)" in block, f"{label}: Original Goal must render Markdown"
                    assert "renderInlineMarkdown(line)" in block, f"{label}: Build Report bullets must render inline Markdown"
                    assert "renderMarkdown(frSections.changes.narrative)" in block, f"{label}: Build Report narrative must render Markdown"
                    assert "renderInlineMarkdown(v.label)" in block and "renderInlineMarkdown(v.detail)" in block, f"{label}: Done Cases must render inline Markdown"
                    assert "renderInlineMarkdown(d.question)" in block and "renderMarkdown(d.answer)" in block, f"{label}: Decisions must render Markdown"
                    assert "renderInlineMarkdown(r.summary)" in block, f"{label}: Follow-up Rounds must render inline Markdown"
                    assert "renderInlineMarkdown(lim.title)" in block and "renderInlineMarkdown(lim.detail)" in block, f"{label}: Limitations must render inline Markdown"
                    assert "renderInlineMarkdown(shot.unavailable_reason" in block, f"{label}: unavailable screenshot reason must render inline Markdown"
                    assert "No screenshots recorded for this task." in block, f"{label}: null screenshots.note falls back cleanly"
                    assert "No decisions or follow-up rounds recorded." in block, f"{label}: null decisions_and_rounds.narrative falls back cleanly"
                    assert "No remaining limitations recorded." in block, f"{label}: null limitations.summary falls back cleanly"
                    assert "{{ frSections.summary.text }}" not in block and "{{ frGoalOriginal }}" not in block, f"{label}: no raw Summary/Goal interpolation"
                    assert "{{ v.label }}" not in block and "{{ v.detail }}" not in block, f"{label}: no raw Done Case interpolation"
                    assert "{{ c.command }}" in block, f"{label}: check commands must remain literal"
                assert "renderInlineMarkdown(sh.caption, false)" in desk_block, "desktop: screenshot tile caption inside button disables nested links"
                assert "renderInlineMarkdown(shot.caption)" in mobile_block, "mobile: screenshot caption renders inline Markdown"
                assert "renderInlineMarkdown(frIntegration.reason)" in finish_rail, "desktop right rail: integration reason renders inline Markdown"

                # Run Node VM behavioral tests against dashboard.html
                node_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(process.env.DASHBOARD_HTML, 'utf8');
const vueCode = fs.readFileSync(process.env.VUE_JS, 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
assert.ok(scripts.length > 0, 'dashboard inline script found');
const mainScript = scripts[scripts.length - 1][1];

const state1 = JSON.parse(process.env.STATE_JSON);
const repA1 = JSON.parse(process.env.REP_A_JSON);
const repA2 = JSON.parse(JSON.stringify(repA1));
repA2.revision = 2;
repA2.sections[0].text = 'Updated revision 2 summary text.';
const repB1 = JSON.parse(process.env.REP_B_JSON);
const repE1 = JSON.parse(process.env.REP_E_JSON);
const repF1 = JSON.parse(process.env.REP_F_JSON);

let currentState = JSON.parse(JSON.stringify(state1));
let currentRepA = repA1;
const reportFetches = [];
let copiedText = '';
let pendingResolvers = [];

function makeDeferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
}

const sandbox = {
  console,
  URL,
  URLSearchParams,
  setTimeout,
  clearTimeout,
  Promise,
  localStorage: { _m: {}, getItem(k){ return this._m[k] ?? null; }, setItem(k,v){ this._m[k] = String(v); }, removeItem(k){ delete this._m[k]; } },
  navigator: { clipboard: { writeText(t){ copiedText = t; return Promise.resolve(); } } },
  history: { pushState(){}, replaceState(){} },
  location: { href: 'http://127.0.0.1:7340/', search: '', pathname: '/' },
  document: {
    documentElement: { dataset: {}, style: {} },
    addEventListener(){},
    removeEventListener(){},
    querySelector(){ return null; },
    getElementById(){ return null; },
    createElement(){ return { style: {}, setAttribute(){}, appendChild(){}, innerHTML: '' }; },
  },
  window: null,
  fetch: async (url) => {
    const u = String(url);
    if (u.startsWith('/api/state')) {
      return { ok: true, status: 200, headers: { get: () => '"etag-1"' }, json: async () => JSON.parse(JSON.stringify(currentState)) };
    }
    if (u.startsWith('/api/task/final-report')) {
      reportFetches.push(u);
      if (u.includes('task=report-a')) {
        if (sandbox.__deferNextReportA) {
          const d = makeDeferred();
          sandbox.__deferNextReportA = false;
          pendingResolvers.push(() => d.resolve({ ok: true, status: 200, headers: { get: () => null }, json: async () => JSON.parse(JSON.stringify(currentRepA)) }));
          return d.promise;
        }
        return { ok: true, status: 200, headers: { get: () => null }, json: async () => JSON.parse(JSON.stringify(currentRepA)) };
      }
      if (u.includes('task=report-b')) {
        return { ok: true, status: 200, headers: { get: () => null }, json: async () => JSON.parse(JSON.stringify(repB1)) };
      }
      if (u.includes('task=early-cancel')) {
        return { ok: true, status: 200, headers: { get: () => null }, json: async () => JSON.parse(JSON.stringify(repE1)) };
      }
      if (u.includes('task=report-failed')) {
        return { ok: true, status: 200, headers: { get: () => null }, json: async () => JSON.parse(JSON.stringify(repF1)) };
      }
      return { ok: false, status: 404, headers: { get: () => null }, json: async () => ({ error: 'unavailable-final-report' }) };
    }
    return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({}), text: async () => '' };
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(vueCode, sandbox);

// Capture setup() return value by wrapping Vue.createApp
let exposed = null;
sandbox.Vue.createApp = function(rootComp) {
  return {
    mount() {
      exposed = rootComp.setup({}, { emit(){} });
      return exposed;
    }
  };
};
vm.runInContext(mainScript, sandbox);

(async () => {
  assert.ok(exposed, 'Vue setup exposed');
  await exposed.pollState(true);
  // Polling on project overview must NOT fetch any final reports
  assert.equal(reportFetches.length, 0, 'no final-report fetch before opening Finish');

  // Open report-a (already at finish stage)
  exposed.selectTask('work/project', 'report-a');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(reportFetches.length, 1, 'fetches only selected task report-a');
  assert.ok(reportFetches[0].includes('task=report-a'));
  assert.equal(exposed.activeFinalReport.value?.task_id, 'report-a');
  assert.equal(exposed.activeFinalReport.value?.revision, 1);
  assert.equal(exposed.frTitle.value, 'Portable Finish report reader');
  assert.equal(exposed.frSections.value.changes?.title, 'Build Report');
  assert.equal(exposed.frCommits.value.find(c => c.round_id === 1)?.round_id, 1);
  assert.equal(exposed.frCommits.value.find(c => c.phase_id === 1)?.phase_id, 1);

  // Unchanged poll must NOT refetch
  await exposed.pollState(true);
  await new Promise(r => setTimeout(r, 20));
  assert.equal(reportFetches.length, 1, 'unchanged poll must not refetch final-report');

  // New ready revision refreshes the selection
  currentState.projects[0].tasks.find(t => t.id === 'report-a').final_report.revision = 2;
  currentRepA = repA2;
  await exposed.pollState(true);
  await new Promise(r => setTimeout(r, 20));
  assert.equal(reportFetches.length, 2, 'revision bump triggers refetch');
  assert.equal(exposed.activeFinalReport.value?.revision, 2);
  assert.equal(exposed.activeFinalReport.value?.sections[0].text, 'Updated revision 2 summary text.');

  // Stale response discarding: start slow fetch for report-a (rev 3), then switch to report-b
  currentState.projects[0].tasks.find(t => t.id === 'report-a').final_report.revision = 3;
  sandbox.__deferNextReportA = true;
  await exposed.pollState(true);
  exposed.selectTask('work/project', 'report-b');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(exposed.activeFinalReport.value?.task_id, 'report-b');
  // Now resolve the stale report-a response
  while (pendingResolvers.length) pendingResolvers.shift()();
  await new Promise(r => setTimeout(r, 20));
  assert.equal(exposed.activeFinalReport.value?.task_id, 'report-b', 'stale response must be discarded');

  // Early cancellation from Archive opens Finish and reads report without changing task.stage
  exposed.selectTask('work/project', 'early-cancel');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(exposed.task.value.stage, 'prototype', 'early cancellation keeps its actual stage');
  assert.equal(exposed.viewedStage.value, 'finish', 'opening archived early cancellation with report shows Finish');
  assert.equal(exposed.activeFinalReport.value?.task_id, 'early-cancel');
  assert.equal(exposed.frTitle.value, 'Cancelled at Prototype');
  assert.equal(exposed.frSections.value.changes?.title, 'Build Report');
  assert.equal(exposed.frSections.value.screenshots?.note, null);
  assert.equal(exposed.frSections.value.decisions_and_rounds?.narrative, null);
  assert.equal(exposed.frSections.value.limitations?.summary, null);
  assert.equal(exposed.frScreenshots.value.length, 0);
  assert.equal(exposed.frDecisions.value.length, 0);
  assert.equal(exposed.frRounds.value.length, 0);
  assert.equal(exposed.frLimitations.value.length, 0);
  assert.equal(exposed.renderMarkdown(null), '');
  assert.equal(exposed.renderInlineMarkdown(null), '');
  assert.deepEqual(exposed.frHeaderBadges.value, [{ label: 'Cancelled', cls: 'tag-del' }]);

  // D2: Cancelled task with explicit report generation in pending/running/failed keeps Cancelled (tag-del) primary badge
  const cancelTask = currentState.projects[0].tasks.find(t => t.id === 'early-cancel');
  const origCancelReport = JSON.parse(JSON.stringify(cancelTask.final_report));
  for (const [st, expectedSecond] of [
    ['pending', { label: 'Pending', cls: 'tag-bl', live: false }],
    ['running', { label: 'Generating', cls: 'tag-bl', live: true }],
    ['failed', { label: 'Report Failed', cls: 'tag-del' }],
  ]) {
    cancelTask.final_report = { ...origCancelReport, status: st };
    await exposed.pollState(true);
    await new Promise(r => setTimeout(r, 20));
    assert.deepEqual(
      exposed.frHeaderBadges.value,
      [{ label: 'Cancelled', cls: 'tag-del' }, expectedSecond],
      `cancelled task with report status=${st} must keep Cancelled primary badge`,
    );
  }
  cancelTask.final_report = origCancelReport;
  await exposed.pollState(true);
  await new Promise(r => setTimeout(r, 20));

  // Failed report: copying retry command only copies to clipboard
  exposed.selectTask('work/project', 'report-failed');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(exposed.task.value.final_report.status, 'failed');
  exposed.copyCommand('runweld finish report report-failed', 'Retry command');
  assert.equal(copiedText, 'runweld finish report report-failed');

  // Safe image data validation
  assert.ok(exposed.safeReportImageSrc(repA1.sections[3].items[0]).startsWith('data:image/png;base64,'));
  assert.equal(exposed.safeReportImageSrc({ status: 'available', mime_type: 'image/svg+xml', data_base64: 'PHN2Zz4=' }), '');
  assert.equal(exposed.safeReportImageSrc({ status: 'unavailable', mime_type: null, data_base64: null }), '');

  // Note #2(2): frCheckStatusBadges reflects required passes + not_reached for report-a
  exposed.selectTask('work/project', 'report-a');
  await new Promise(r => setTimeout(r, 20));
  assert.deepEqual(exposed.frCheckStatusBadges.value, [
    { label: '2 req PASS', cls: 'tag-ok' },
    { label: '1 NOT REACHED', cls: 'tag-warn' },
  ]);

  // Desktop Finish right rail is active without Executors, and gallery/lightbox Prev/Next work
  assert.equal(exposed.showRightRail.value, true, 'Finish uses 3-column right rail on desktop');
  assert.equal(exposed.showExecutorsInRightRail.value, false, 'Finish omits Executors from right rail');
  assert.equal(exposed.frGalleryShots.value.length, 1);
  assert.equal(exposed.visibleFrShots.value.length, 1);

  // Lightbox zoom open, Prev/Next, & dismiss
  exposed.openReportLightbox(repA1.sections[3].items[0]);
  assert.ok(exposed.reportLightbox.value, 'lightbox opened');
  assert.equal(exposed.lightboxCaseLabel.value, 'Case #1');
  exposed.reportLightboxZoomIn();
  assert.ok(exposed.reportLightboxZoom.value > 1);
  exposed.closeReportLightbox();
  assert.equal(exposed.reportLightbox.value, null, 'lightbox dismissed');

  // Final Report Markdown formatting & XSS safety (Goal, Captions, Done Cases, What Changed bullets)
  const goalHtml = exposed.renderMarkdown(repA1.sections[1].original);
  assert.ok(!/<img\b/i.test(goalHtml) && goalHtml.includes('&lt;img src=x onerror=alert(1)&gt;'), 'Final Report goal escapes raw HTML: ' + goalHtml);
  const capHtml = exposed.renderInlineMarkdown(repA1.sections[3].items[0].caption, false);
  assert.ok(!/<script\b/i.test(capHtml) && capHtml.includes('&lt;script&gt;alert(1)&lt;/script&gt;'), 'Final Report caption escapes script tag: ' + capHtml);
  const dcHtml = exposed.renderInlineMarkdown('Verify `final-report.json` with **safe** [link](javascript:alert(1)) & <svg onload=alert(1)>');
  assert.ok(dcHtml.includes('<code>final-report.json</code>') && dcHtml.includes('<strong>safe</strong>'), dcHtml);
  assert.ok(!/<svg\b/i.test(dcHtml) && !/href\s*=\s*["']\s*javascript:/i.test(dcHtml), 'Done Case XSS payload blocked: ' + dcHtml);
  // frChangeLines strips bullet markers while preserving leading **bold** / *italic* Markdown
  const origChanges = exposed.activeFinalReport.value.sections[2].narrative;
  exposed.activeFinalReport.value.sections[2].narrative = '- Added `renderInlineMarkdown`\n**Phase 2:** Updated *Final Report* reader\n* Fixed `frChangeLines`';
  assert.deepEqual(Array.from(exposed.frChangeLines.value), [
    'Added `renderInlineMarkdown`',
    '**Phase 2:** Updated *Final Report* reader',
    'Fixed `frChangeLines`',
  ]);
  assert.equal(
    exposed.renderInlineMarkdown(exposed.frChangeLines.value[1]),
    '<strong>Phase 2:</strong> Updated <em>Final Report</em> reader',
  );
  exposed.activeFinalReport.value.sections[2].narrative = origChanges;

  console.log('NODE_VM_OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
                res_node = subprocess.run(
                    ["node", "-e", node_script],
                    cwd=str(root),
                    env={
                        **os.environ,
                        "DASHBOARD_HTML": str(REPO_ROOT / "src" / "runweld" / "ui" / "dashboard.html"),
                        "VUE_JS": str(REPO_ROOT / "src" / "runweld" / "ui" / "vendor" / "vue.global.prod.js"),
                        "STATE_JSON": json.dumps(state_json),
                        "REP_A_JSON": json.dumps(doc_a),
                        "REP_B_JSON": json.dumps(doc_b),
                        "REP_E_JSON": json.dumps(doc_e),
                        "REP_F_JSON": json.dumps(doc_f),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert res_node.returncode == 0 and "NODE_VM_OK" in res_node.stdout, (
                    f"Node VM check failed (rc={res_node.returncode}):\nSTDOUT:\n{res_node.stdout}\nSTDERR:\n{res_node.stderr}"
                )
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
