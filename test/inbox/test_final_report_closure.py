"""Phase 2 tests: preserve evidence through closure (local merges, PR confirm,
deterministic cancellation, image capture, stats, cleanup refresh, pruning).
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import tempfile
import unittest

from cli_helpers import (
    complete_clarify,
    git_run,
    init_factory,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    stop_test_runtime,
    verification_steps,
    write_run_contract,
)

from runweld.core.final_report import (
    CANONICAL_SECTION_IDS,
    FINAL_REPORT_FILENAME,
    MAX_IMAGE_BYTES,
    find_local_paths,
)
from runweld.state import db, store
from runweld.workflow.final_report import (
    build_recorded_facts,
    finalize_closed_task,
    publish_final_report_document,
    refresh_final_report_cleanup,
)
from runweld.workflow.report import DURABLE_TASK_FILES, prune_expired_ephemeral_files

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\x0bIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
WEBP_BYTES = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"


SCENARIO = {
    "setup": "Start with the fixture repository and seeded example data",
    "action": "Open the implemented fixture",
    "interactions": ["Read the generated content"],
    "expected": "The generated file contains the expected value",
    "cleanup": "Remove temporary test data",
    "needs": [],
    "mocks": [],
}


def advance_to_finish(
    repo: Path,
    sdir: Path,
    task_id: str,
    *,
    how: str = "ff-only",
    with_worktree_capture: bool = False,
    with_final_artifact: bool = False,
    with_extra_evidence_cases: bool = False,
) -> tuple[store.TaskRef, str, str]:
    """Create a task, take it through build/review/judge/land/human-gate to `finish`."""
    run_cli(
        [
            "task",
            "start",
            task_id,
            "--goal",
            f"Ship {task_id} cleanly",
            "--finish-how",
            how,
            *(
                ["--implementer-model", "repeated-fixture-model", "--no-delete-backups"]
                if task_id in ("ff-merge", "noff-merge")
                else []
            ),
            "--json",
        ],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    tref = store.resolve_task_ref(repo, task_id=task_id)
    complete_clarify(task_id, result="Agreed fixture outcome", cwd=repo, state_dir=sdir)
    run_cli(
        ["prototype", "skip", task_id, "--by", "alice", "--words", "skip", "--reason", "cli"],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )

    # Write a prototype HTML file to verify it is excluded from final report screenshots.
    proto_dir = tref.task_dir / "artifacts" / "prototypes"
    proto_dir.mkdir(parents=True, exist_ok=True)
    (proto_dir / "preview.html").write_text("<html><body>proto</body></html>", encoding="utf-8")

    # Plan with 2 Done cases
    plan_text = """# Plan: Fixture

Clarify: completed
Prototype: skipped

## Result

Fixture result.

## Approach

Fixture approach.

## Out of scope

None.

## Phases

### Phase 1: Implement fixture

Build the fixture file.

Territory: app.txt
Waits: none

## Checks

- `true`

## Done

1. Worktree screenshot case passes
2. Standalone or device case
"""
    (tref.task_dir / "plan.md").write_text(plan_text, encoding="utf-8")
    (tref.task_dir / "summary.md").write_text("# Summary\n\nFixture summary.\n", encoding="utf-8")
    write_run_contract(tref.task_dir, phase_checks={1: ["test -s app.txt"]}, verification={1: SCENARIO, 2: SCENARIO})
    run_cli(["plan", "compile", task_id], cwd=repo, state_dir=sdir, check=True)
    satisfy_baseline(task_id, cwd=repo, state_dir=sdir)
    rev = json.loads(run_cli(["plan", "review", task_id, "--json"], cwd=repo, state_dir=sdir, check=True).stdout)[
        "revision"
    ]
    run_cli(
        ["plan", "approve", task_id, "--revision", rev, "--by", "alice", "--words", "approved"],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    run_cli(["build", "start", task_id], cwd=repo, state_dir=sdir, check=True)

    # Make a commit in the worktree
    wt = tref.worktree
    (wt / "app.txt").write_text(f"hello {task_id}\n", encoding="utf-8")
    git_run(["add", "app.txt"], cwd=wt)
    git_run(["commit", "-m", f"feat({task_id}): implement fixture"], cwd=wt)
    phase_sha = git_run(["rev-parse", "HEAD"], cwd=wt).strip()

    run_cli(["build", "phase", "start", "1", task_id], cwd=repo, state_dir=sdir, check=True)
    if with_extra_evidence_cases:
        run_cli(
            [
                "build",
                "phase",
                "report",
                "1",
                task_id,
                "--became",
                "Started fixture",
                "--commit",
                phase_sha,
                "--check",
                "test -s app.txt",
                "failed: fixture data was missing",
            ],
            cwd=repo,
            state_dir=sdir,
            check=True,
        )
        refused = run_cli(["build", "phase", "done", "1", task_id], cwd=repo, state_dir=sdir)
        assert refused.returncode != 0
    run_cli(
        [
            "build",
            "phase",
            "report",
            "1",
            task_id,
            "--became",
            f"Implemented {task_id}",
            "--commit",
            phase_sha,
            "--check",
            "test -s app.txt",
            "passed",
        ],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    run_cli(["build", "phase", "done", "1", task_id], cwd=repo, state_dir=sdir, check=True)

    # Review cycle 1 (will be superseded if we do a round, or kept as final)
    run_cli(["review", "start", task_id], cwd=repo, state_dir=sdir, check=True)
    reviewed_head = git_run(["rev-parse", "HEAD"], cwd=wt).strip()

    # Record checks
    for chk_cmd in store.load_state(tref)["run"]["checks"]["full"]:
        run_cli(
            ["review", "checks", "record", task_id, "--cmd", chk_cmd, "--exit", "0", "--head", reviewed_head],
            cwd=repo,
            state_dir=sdir,
            check=True,
        )
    base_sha = store.load_state(tref)["base"]
    run_cli(
        ["review", "complete", task_id, "--assignment", "cycle-1-initial", "--range", f"{base_sha}..{reviewed_head}"],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )

    # Check verify brief documents artifacts/final/<reviewed-head>/ convention
    vb_out = json.loads(
        run_cli(["review", "verify", "brief", task_id, "--json"], cwd=repo, state_dir=sdir, check=True).stdout
    )
    brief_text = Path(vb_out["brief"]).read_text(encoding="utf-8")
    assert (
        f"artifacts/final/{reviewed_head}" in brief_text
    ), f"verify brief missing artifacts/final/<reviewed-head> convention:\n{brief_text}"

    # Captures
    if with_worktree_capture:
        wt_shot = wt / "wt-capture.png"
        wt_shot.write_bytes(PNG_BYTES)
        wt_shot.unlink()
    # Let's place case 1 capture inside worktree (tracked or in task artifacts)
    cap1 = tref.task_dir / "artifacts" / "case-1.png"
    cap1.parent.mkdir(parents=True, exist_ok=True)
    cap1.write_bytes(PNG_BYTES)

    if with_worktree_capture:
        pass

    run = store.load_state(tref)["run"]

    def verify_case(case, **kwargs):
        steps = verification_steps(tref.task_dir, case, run=run, **kwargs)
        run_cli(
            [
                "review",
                "verify",
                "result",
                task_id,
                "--cycle",
                "1",
                "--head",
                reviewed_head,
                "--case",
                str(case),
                "--steps-json",
                json.dumps(steps),
            ],
            cwd=repo,
            state_dir=sdir,
            check=True,
        )

    verify_case(1, capture=cap1)
    if with_extra_evidence_cases:
        verify_case(2, outcome="not-reached", detail="requires physical iPhone device")
        facts = build_recorded_facts(tref, store.load_state(tref))
        assert facts["done_cases"][1]["status"] == "not_reached"
        assert any(lim["kind"] == "unreached_case" and lim["source"] == "2" for lim in facts["limitations"])
    cap2 = tref.task_dir / "artifacts" / "case-2.log"
    cap2.write_text("ok\n", encoding="utf-8")
    verify_case(2, capture=cap2)

    if with_final_artifact:
        final_dir = tref.task_dir / "artifacts" / "final" / reviewed_head
        final_dir.mkdir(parents=True, exist_ok=True)
        (final_dir / "hero.jpg").write_bytes(JPEG_BYTES)
        (final_dir / "notes.txt").write_text("unrelated text", encoding="utf-8")
        (final_dir / "preview.html").write_text("<html>proto</html>", encoding="utf-8")

    # Judge pass + land rewrite (amend commit message so landed_head != reviewed_head!)
    run_cli(
        [
            "judge",
            "verdict",
            "pass",
            task_id,
            "--predicted",
            "pass",
            "--engine",
            "test",
            "--report",
            "looks good",
            "--retro",
            "no",
            "--changes-json",
            json.dumps([{"behavior": "Implemented planned phase", "plan_ref": "Phase 1"}]),
        ],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    run_cli(["judge", "land", "backup", task_id], cwd=repo, state_dir=sdir, check=True)
    git_run(["commit", "--amend", "-m", f"feat({task_id}): landed clean commit"], cwd=wt)
    landed_head = git_run(["rev-parse", "HEAD"], cwd=wt).strip()
    assert landed_head != reviewed_head, "expected land rewrite to change HEAD"
    run_cli(
        ["judge", "land", "record", task_id, "--head", landed_head, "--summary", "Cleaned commit message"],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    run_cli(["judge", "land", "verify", task_id], cwd=repo, state_dir=sdir, check=True)

    # Human gate
    run_cli(
        ["human-gate", "page", "write", task_id, "--guide", "# Guide\n\nAll good.\n", "--message", f"Merge {task_id}"],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    run_cli(
        ["human-gate", "accept", task_id, "--by", "alice", "--words", "ship it"],
        cwd=repo,
        state_dir=sdir,
        check=True,
    )
    return tref, reviewed_head, landed_head


class FinalReportClosureTests(unittest.TestCase):
    def test_preserve_evidence_through_closure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-fr-p2-") as tmp:
            tmp_path = Path(tmp)
            sdir = init_state_env(tmp_path)
            repo = make_repo(tmp_path)
            init_factory(tmp_path, "personal", state_dir=sdir)
            onboard_repo(repo, factory_name="personal", state_dir=sdir)
            try:
                # Confirm final-report.json is registered as a durable task file
                assert FINAL_REPORT_FILENAME in DURABLE_TASK_FILES, DURABLE_TASK_FILES

                # ------------------------------------------------------------------
                # 1. Local ff-only merge: captures survive worktree deletion, land rewrite matched,
                #    prototypes & unrelated files excluded, report.md + final-report.json written.
                # ------------------------------------------------------------------
                tref_ff, rev_head_ff, land_head_ff = advance_to_finish(
                    repo,
                    sdir,
                    "ff-merge",
                    how="ff-only",
                    with_final_artifact=True,
                    with_extra_evidence_cases=True,
                )
                # Also test a worktree-resident capture by placing a committed/accessible file in worktree
                # and pointing case 1's capture to it directly in state before finish apply.
                wt_img = tref_ff.worktree / "app.txt"  # just check worktree exists
                assert wt_img.is_file()
                (repo / ".git" / "info" / "exclude").write_text("__pycache__/\nlocal-keep.tmp\n", encoding="utf-8")
                wt_cap_dir = tref_ff.worktree / "__pycache__"  # disposable cache dir cleaned by cleanup_task_worktree!
                wt_cap_dir.mkdir(exist_ok=True)
                wt_cap_file = wt_cap_dir / "worktree-shot.png"
                wt_cap_file.write_bytes(WEBP_BYTES)
                with store.mutate_state(tref_ff) as st:
                    st["review"]["cycles"][-1]["results"][0]["capture"] = str(wt_cap_file)

                ff_out = json.loads(
                    run_cli(["finish", "apply", "ff-merge", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert ff_out["status"] == "merged", ff_out
                assert not tref_ff.worktree.exists(), "worktree should be deleted after ff-only cleanup"

                # Both report.md and final-report.json exist
                assert (tref_ff.task_dir / "report.md").is_file()
                fr_path_ff = tref_ff.task_dir / FINAL_REPORT_FILENAME
                assert fr_path_ff.is_file()
                doc_ff = json.loads(fr_path_ff.read_text(encoding="utf-8"))
                assert doc_ff["status"] == "pending", doc_ff
                assert doc_ff["revision"] == 1
                assert doc_ff["sections"] is None
                rf_ff = doc_ff["recorded_facts"]
                assert rf_ff["phases"][0]["waits"] == []
                assert rf_ff["integration"]["outcome"] == "merged"
                assert rf_ff["integration"]["mode"] == "ff-only"
                assert rf_ff["integration"]["merge_sha"] == land_head_ff
                assert rf_ff["integration"]["merge_sha_known"] is True
                assert rf_ff["integration"]["cleanup_status"] == "completed"
                # Checks matched despite land rewrite (reviewed_head != land_head)!
                assert any(
                    c["command"] == "scripts/check" and c["status"] == "passed" for c in rf_ff["commands"]
                ), rf_ff["commands"]
                # Both cases passed on the integrated revision after the device case was retried.
                dc_by_id = {c["id"]: c for c in rf_ff["done_cases"]}
                assert dc_by_id["1"]["status"] == "passed" and dc_by_id["1"]["attachment_unavailable"] is False
                assert dc_by_id["2"]["status"] == "passed"
                local_report = (tref_ff.task_dir / "report.md").read_text()
                assert "requires physical iPhone device" in local_report
                assert "retry of `cycle-1-case-2-attempt-1`" in local_report
                assert "interaction-1" in local_report and rev_head_ff[:12] in local_report
                assert "failed: fixture data was missing" in local_report and "test -s app.txt" in local_report
                assert str(tref_ff.task_dir) not in json.dumps(doc_ff)
                assert "## Project settings to consider" not in local_report

                # DB metadata & candidates persisted separately from blobs
                meta_ff = db.get_final_report_meta(tref_ff.pk)
                assert meta_ff is not None
                assert meta_ff["status"] == "pending"
                assert meta_ff["revision"] == 1
                assert meta_ff["generation_id"], "expected durable generation_id"
                assert "data_blob" not in meta_ff and "recorded_facts" not in meta_ff

                cands_ff = db.list_final_report_candidates(tref_ff.pk, include_data=True)
                cand_names = [c["name"] for c in cands_ff]
                assert "worktree-shot.png" in cand_names, f"worktree capture should survive cleanup: {cand_names}"
                assert "hero.jpg" in cand_names, f"final artifact should be admitted: {cand_names}"
                assert "preview.html" not in cand_names, f"HTML prototype must be excluded: {cand_names}"
                assert "notes.txt" not in cand_names, f"unrelated file must be excluded: {cand_names}"
                by_name = {c["name"]: c for c in cands_ff}
                assert base64.b64decode(by_name["worktree-shot.png"]["data_base64"]) == WEBP_BYTES
                assert by_name["worktree-shot.png"]["mime_type"] == "image/webp"
                assert base64.b64decode(by_name["hero.jpg"]["data_base64"]) == JPEG_BYTES
                assert by_name["hero.jpg"]["source_case"] is None

                # Offline contract check passes!
                chk_ff = json.loads(
                    run_cli(["finish", "report", "check", "ff-merge", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert chk_ff["valid"] is True, chk_ff

                # ------------------------------------------------------------------
                # 2. Merge-request flow: apply & link create NO report; confirm creates pending
                #    report with unknown merge SHA + pending cleanup; cleanup refresh updates facts
                #    without enqueuing a second reporter.
                # ------------------------------------------------------------------
                tref_mr, _rev_mr, _land_mr = advance_to_finish(repo, sdir, "mr-flow", how="merge-request")

                # Apply in merge-request mode -> NO report
                run_cli(["finish", "apply", "mr-flow", "--json"], cwd=repo, state_dir=sdir, check=True)
                assert not (tref_mr.task_dir / FINAL_REPORT_FILENAME).exists()
                assert db.get_final_report_meta(tref_mr.pk) is None

                # Link PR -> NO report
                run_cli(
                    ["finish", "link", "https://example.com/org/repo/pull/42", "mr-flow", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                assert not (tref_mr.task_dir / FINAL_REPORT_FILENAME).exists()
                assert db.get_final_report_meta(tref_mr.pk) is None

                # Add an unknown ignored file so cleanup stays pending on confirm
                (tref_mr.worktree / ".gitignore").write_text("local-keep.tmp\n", encoding="utf-8")
                # .gitignore would make worktree dirty; use .git/info/exclude in main repo instead.
                (tref_mr.worktree / ".gitignore").unlink()
                exclude_file = repo / ".git" / "info" / "exclude"
                exclude_file.write_text("local-keep.tmp\n", encoding="utf-8")
                leftover = tref_mr.worktree / "local-keep.tmp"
                leftover.write_text("keep me", encoding="utf-8")

                with store.mutate_state(tref_mr) as st:
                    st["plan"]["phases"][0].pop("waits")
                run_cli(["finish", "confirm", "mr-flow", "--json"], cwd=repo, state_dir=sdir, check=True)
                fr_mr = json.loads((tref_mr.task_dir / FINAL_REPORT_FILENAME).read_text(encoding="utf-8"))
                assert fr_mr["status"] == "pending"
                assert fr_mr["revision"] == 1
                legacy_phases = fr_mr["recorded_facts"]["phases"]
                assert legacy_phases and all("waits" not in phase for phase in legacy_phases)
                integ_mr = fr_mr["recorded_facts"]["integration"]
                assert integ_mr["outcome"] == "merged"
                assert integ_mr["mode"] == "merge-request"
                assert integ_mr["request_url"] == "https://example.com/org/repo/pull/42"
                assert integ_mr["merge_sha"] is None and integ_mr["merge_sha_known"] is False
                assert integ_mr["cleanup_status"] == "pending"
                assert "local-keep.tmp" in integ_mr["cleanup_pending"]

                meta_mr_before = db.get_final_report_meta(tref_mr.pk)
                assert meta_mr_before is not None
                gen_id_mr = meta_mr_before["generation_id"]

                # Remove leftover and run finish cleanup -> refreshes cleanup status without new generation!
                with store.mutate_state(tref_mr) as st:
                    st["plan"]["phases"][0]["waits"] = []
                leftover.unlink()
                run_cli(["finish", "cleanup", "mr-flow", "--json"], cwd=repo, state_dir=sdir, check=True)
                fr_mr_after = json.loads((tref_mr.task_dir / FINAL_REPORT_FILENAME).read_text(encoding="utf-8"))
                assert fr_mr_after["status"] == "pending"
                assert fr_mr_after["revision"] == 2
                assert fr_mr_after["recorded_facts"]["phases"] == legacy_phases
                assert fr_mr_after["recorded_facts"]["integration"]["cleanup_status"] == "completed"
                assert fr_mr_after["recorded_facts"]["integration"]["cleanup_pending"] == []
                meta_mr_after = db.get_final_report_meta(tref_mr.pk)
                assert meta_mr_after is not None
                assert meta_mr_after["generation_id"] == gen_id_mr, "cleanup refresh must not enqueue a new reporter"
                assert meta_mr_after["revision"] == 2
                chk_mr = json.loads(
                    run_cli(["finish", "report", "check", "mr-flow", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert chk_mr["valid"] is True, chk_mr

                # ------------------------------------------------------------------
                # 3. Deterministic cancellation at Prototype with multilingual goal + local path
                # ------------------------------------------------------------------
                goal_ru = f"Исправить экспорт из {tmp_path}/secret/data.csv без потерь"
                run_cli(
                    ["task", "start", "cancel-proto", "--goal", goal_ru, "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_can = store.resolve_task_ref(repo, task_id="cancel-proto")
                complete_clarify("cancel-proto", result="Agreed fixture outcome", cwd=repo, state_dir=sdir)
                # Now at stage == prototype
                run_cli(
                    [
                        "task",
                        "cancel",
                        "cancel-proto",
                        "--by",
                        "bob",
                        "--reason",
                        f"Superseded by {tmp_path}/other-plan.md",
                        "--json",
                    ],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                fr_can_path = tref_can.task_dir / FINAL_REPORT_FILENAME
                assert fr_can_path.is_file()
                fr_can = json.loads(fr_can_path.read_text(encoding="utf-8"))
                assert fr_can["status"] == "ready", fr_can
                assert fr_can["mode"] == "deterministic", fr_can
                assert fr_can["revision"] == 1
                assert [s["id"] for s in fr_can["sections"]] == list(CANONICAL_SECTION_IDS)
                assert "Исправить экспорт" in fr_can["sections"][1]["original"]
                assert not find_local_paths(json.dumps(fr_can), forbidden_roots=[str(tmp_path), str(sdir), str(repo)])
                integ_can = fr_can["sections"][7]
                assert integ_can["outcome"] == "cancelled"
                assert integ_can["stage"] == "prototype"
                assert integ_can["by"] == "bob"
                assert integ_can["mode"] is None and integ_can["target"] is None
                assert fr_can["sections"][2]["phases"] == []
                assert fr_can["sections"][2]["commits"] == []
                meta_can = db.get_final_report_meta(tref_can.pk)
                assert meta_can is not None
                assert meta_can["status"] == "ready" and meta_can["mode"] == "deterministic" and meta_can["generation_id"] == ""
                chk_can = json.loads(
                    run_cli(
                        ["finish", "report", "check", "cancel-proto", "--json"], cwd=repo, state_dir=sdir, check=True
                    ).stdout
                )
                assert chk_can["valid"] is True, chk_can

                run_cli(
                    ["task", "start", "cancel-build", "--goal", "Stop a branching build", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_graph = store.resolve_task_ref(repo, task_id="cancel-build")
                with store.mutate_state(tref_graph) as st:
                    st["stage"] = "build"
                    st["plan"]["phases"] = [
                        {"n": 30, "title": "First branch", "status": "running", "waits": [60]},
                        {
                            "n": 60,
                            "title": f"Root at {repo}/app.txt",
                            "status": "done",
                            "waits": [],
                            "report": {"became": "Delivered the root change", "commits": [land_head_ff]},
                        },
                        {"n": 50, "title": "Join", "status": "waiting", "waits": [40, 30]},
                        {"n": 40, "title": "Second branch", "status": "done", "waits": [60]},
                    ]
                run_cli(
                    ["task", "cancel", "cancel-build", "--by", "bob", "--reason", "Superseded", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                graph_path = tref_graph.task_dir / FINAL_REPORT_FILENAME
                graph_report = json.loads(graph_path.read_text(encoding="utf-8"))
                assert graph_report["status"] == "ready", graph_report
                graph_phases = db.get_final_report_record(tref_graph.pk)["recorded_facts"]["phases"]
                assert [(p["id"], p["status"], p["waits"]) for p in graph_phases] == [
                    (30, "running", [60]),
                    (40, "done", [60]),
                    (50, "waiting", [40, 30]),
                    (60, "done", []),
                ]
                changes = graph_report["sections"][2]
                assert changes["phases"] == graph_phases
                root_phase = graph_phases[-1]
                assert str(repo) not in root_phase["title"]
                assert root_phase["summary"] == "Delivered the root change"
                assert root_phase["commits"] == [land_head_ff]
                assert any(c["sha"] == land_head_ff and c["phase_id"] == 60 for c in changes["commits"]), changes

                with store.mutate_state(tref_graph) as st:
                    st["plan"]["phases"][2]["waits"] = [30]
                graph_state = store.load_state(tref_graph)
                refresh_final_report_cleanup(tref_graph, graph_state)
                refreshed_graph = json.loads(graph_path.read_text(encoding="utf-8"))
                assert refreshed_graph["revision"] == graph_report["revision"] + 1
                assert refreshed_graph["sections"][2]["phases"] == graph_phases
                run_cli(["finish", "report", "check", "cancel-build", "--json"], cwd=repo, state_dir=sdir, check=True)

                refreshed_graph["sections"][2]["phases"][2]["waits"] = [30]
                graph_path.write_text(json.dumps(refreshed_graph), encoding="utf-8")
                tampered = run_cli(["finish", "report", "check", "cancel-build", "--json"], cwd=repo, state_dir=sdir)
                assert tampered.returncode != 0
                assert any("sections[2].phases" in err for err in json.loads(tampered.stdout)["errors"])
                before_refresh = db.get_final_report_record(tref_graph.pk)
                tampered_bytes = graph_path.read_bytes()
                refresh_final_report_cleanup(tref_graph, graph_state)
                assert db.get_final_report_record(tref_graph.pk) == before_refresh
                assert graph_path.read_bytes() == tampered_bytes

                for change in [
                    {"n": 0},
                    {"n": True},
                    {"n": "invalid"},
                    {"n": 60},
                    {"waits": None},
                    {"waits": [60, 60]},
                    {"waits": [50]},
                ]:
                    phases = graph_state["plan"]["phases"]
                    invalid_state = {
                        **graph_state,
                        "plan": {"phases": [{**phases[0], **change}, *phases[1:]]},
                    }
                    fallback = build_recorded_facts(tref_graph, invalid_state, attempts=[], snapshot={})
                    assert fallback["phases"] and all("waits" not in p for p in fallback["phases"]), fallback

                # ------------------------------------------------------------------
                # 4. Subsequent round lacking fresh verification + overlapping agent attempts
                #    + cached tokens separate from input+output + reporter attempts excluded
                # ------------------------------------------------------------------
                run_cli(
                    ["task", "start", "round-stale", "--goal", "Verify no stale pass", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_rs = store.resolve_task_ref(repo, task_id="round-stale")
                with store.mutate_state(tref_rs) as st:
                    st["created_at"] = "2026-12-16T09:00:00Z"
                    st["stage"] = "review"
                    st["run"]["checks"]["full"] = ["scripts/check"]
                    st["run"]["checks"]["required"] = ["scripts/check", "scripts/required-only"]
                    st["plan"]["done_cases"] = [{"n": 1, "text": "Case one", "manual": False}]
                    st["review"]["cycles"] = [
                        {
                            "id": 1,
                            "round": None,
                            "head": "1111111111111111111111111111111111111111",
                            "checks": [
                                {
                                    "cmd": "scripts/check",
                                    "exit_code": 0,
                                    "head": "1111111111111111111111111111111111111111",
                                    "at": "2026-12-16T09:10:00Z",
                                },
                            ],
                            "results": [
                                {
                                    "case": 1,
                                    "outcome": "passed",
                                    "capture": None,
                                    "detail": None,
                                    "cycle": 1,
                                    "head": "1111111111111111111111111111111111111111",
                                },
                            ],
                            "reviews": [],
                            "findings": [],
                            "fixes": [],
                        },
                        {
                            "id": 2,
                            "round": 1,
                            "head": "2222222222222222222222222222222222222222",
                            "checks": [],
                            "results": [],
                            "reviews": [],
                            "findings": [],
                            "fixes": [],
                        },
                    ]
                    st["rounds"] = [
                        {
                            "n": 1,
                            "kind": "human",
                            "status": "done",
                            "notes": [],
                            "report": {"became": "tweaked UI", "commits": []},
                        }
                    ]

                # Seed overlapping agent attempts + a reporter attempt that MUST be excluded from stats
                with db.transaction() as conn:
                    conn.execute(
                        """INSERT INTO task_attempts(task_pk, stage, subkey, role, provider, model, effort, status, started_at, ended_at, input_tokens, output_tokens, cached_tokens)
                           VALUES (?, 'build', 'phase-1', 'implementer', 'claude', 'claude-sonnet', 'medium', 'ok', '2026-12-16T09:05:00Z', '2026-12-16T09:15:00Z', 1000, 400, 300)""",
                        (tref_rs.pk,),
                    )
                    conn.execute(
                        """INSERT INTO task_attempts(task_pk, stage, subkey, role, provider, model, effort, status, started_at, ended_at, input_tokens, output_tokens, cached_tokens)
                           VALUES (?, 'build', 'phase-2', 'implementer', 'claude', 'claude-sonnet', 'medium', 'ok', '2026-12-16T09:10:00Z', '2026-12-16T09:20:00Z', 2000, 600, 500)""",
                        (tref_rs.pk,),
                    )
                    conn.execute(
                        """INSERT INTO task_attempts(task_pk, stage, subkey, role, provider, model, effort, status, started_at, ended_at, input_tokens, output_tokens, cached_tokens)
                           VALUES (?, 'finish', 'report', 'reporter', 'codex', 'gpt-5', '', 'ok', '2026-12-16T09:25:00Z', '2026-12-16T09:30:00Z', 9999, 9999, 9999)""",
                        (tref_rs.pk,),
                    )

                run_cli(
                    ["task", "cancel", "round-stale", "--by", "alice", "--reason", "superseded", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                fr_rs = json.loads((tref_rs.task_dir / FINAL_REPORT_FILENAME).read_text(encoding="utf-8"))
                assert fr_rs["status"] == "ready" and fr_rs["mode"] == "deterministic"
                rf_rs = db.get_final_report_record(tref_rs.pk)["recorded_facts"]
                # Cycle 2 had no fresh checks/results -> NO stale pass from cycle 1!
                cmd_map = {c["command"]: c for c in rf_rs["commands"]}
                assert cmd_map["scripts/check"]["status"] == "not_run"
                assert (
                    cmd_map["scripts/required-only"]["in_full"] is False
                    and cmd_map["scripts/required-only"]["in_required"] is True
                )
                assert cmd_map["scripts/required-only"]["status"] == "not_run"
                assert rf_rs["done_cases"][0]["status"] == "not_run"
                # Stats: 2 overlapping 10-min attempts -> 1200s agent_seconds, cached separate from total = input + output
                stats = rf_rs["stats"]
                assert stats["agent_seconds"] == 1200.0, stats
                assert stats["tokens"] == {"input": 3000, "cached": 800, "output": 1000, "total": 4000}, stats
                assert stats["counts"] == {"phases": 0, "cycles": 2, "rounds": 1, "attempts": 2}, stats
                assert stats["models"] == ["claude / claude-sonnet / medium"], stats

                # ------------------------------------------------------------------
                # 5. Image boundaries (3 MiB ok, 3 MiB + 1 oversized, symlink, corrupt, missing, unsupported)
                #    & Deferred judge/human items & Pruning survival
                # ------------------------------------------------------------------
                run_cli(
                    ["task", "start", "img-bounds", "--goal", "Check image boundaries", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_ib = store.resolve_task_ref(repo, task_id="img-bounds")
                head_ib = git_run(["rev-parse", "HEAD"], cwd=tref_ib.worktree).strip()
                art_ib = tref_ib.task_dir / "artifacts"
                art_ib.mkdir(parents=True, exist_ok=True)
                final_ib = art_ib / "final" / head_ib
                final_ib.mkdir(parents=True, exist_ok=True)

                exact_3mib = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (MAX_IMAGE_BYTES - 8))
                assert len(exact_3mib) == MAX_IMAGE_BYTES
                (final_ib / "exact-3mib.png").write_bytes(exact_3mib)

                over_3mib = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (MAX_IMAGE_BYTES - 7))
                assert len(over_3mib) == MAX_IMAGE_BYTES + 1
                (final_ib / "over-3mib.png").write_bytes(over_3mib)

                (final_ib / "corrupt.png").write_bytes(b"not a png at all")
                (final_ib / "vector.svg").write_text("<svg></svg>", encoding="utf-8")
                real_target = tmp_path / "outside.png"
                real_target.write_bytes(PNG_BYTES)
                os.symlink(real_target, final_ib / "link.png")

                with store.mutate_state(tref_ib) as st:
                    st["stage"] = "review"
                    st["plan"]["done_cases"] = [{"n": 1, "text": "Passed with missing capture", "manual": False}]
                    st["review"]["cycles"] = [
                        {
                            "id": 1,
                            "round": None,
                            "head": head_ib,
                            "checks": [
                                {"cmd": "scripts/check", "exit_code": 1, "head": head_ib, "at": "2026-12-16T10:00:00Z"},
                            ],
                            "results": [
                                {
                                    "case": 1,
                                    "outcome": "passed",
                                    "capture": str(art_ib / "missing.png"),
                                    "detail": None,
                                    "cycle": 1,
                                    "head": head_ib,
                                },
                            ],
                            "reviews": [],
                            "findings": [],
                            "fixes": [],
                        }
                    ]
                    st["judge"]["verdicts"] = [
                        {
                            "cycle": 1,
                            "head": head_ib,
                            "kind": "pass",
                            "report": "acceptable",
                            "decisions": [{"id": "F-1", "action": "let-through", "reason": "minor cosmetic follow-up"}],
                            "notes": [],
                            "at": "2026-12-16T10:01:00Z",
                        }
                    ]
                    st["notes"] = [
                        {
                            "n": 1,
                            "text": "Follow-up task for dark-mode polish",
                            "cause": "task",
                            "author": "human",
                            "status": "task",
                            "round": None,
                            "source": None,
                            "at": "2026-12-16T10:02:00Z",
                        }
                    ]

                run_cli(
                    ["task", "cancel", "img-bounds", "--by", "alice", "--reason", "superseded", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                fr_ib = json.loads((tref_ib.task_dir / FINAL_REPORT_FILENAME).read_text(encoding="utf-8"))
                assert fr_ib["status"] == "ready" and fr_ib["mode"] == "deterministic"
                rf_ib = db.get_final_report_record(tref_ib.pk)["recorded_facts"]
                cmd_ib = {c["command"]: c for c in rf_ib["commands"]}
                assert cmd_ib["scripts/check"]["status"] == "failed" and cmd_ib["scripts/check"]["exit_code"] == 1
                dc_ib = rf_ib["done_cases"][0]
                assert dc_ib["status"] == "passed" and dc_ib["attachment_unavailable"] is True, dc_ib
                lim_titles = [lim["title"] for lim in rf_ib["limitations"]]
                assert any("Judge let-through: F-1" in t for t in lim_titles), rf_ib["limitations"]
                assert any("Deferred note #1" in t for t in lim_titles), rf_ib["limitations"]

                cands_ib = {c["name"]: c for c in db.list_final_report_candidates(tref_ib.pk, include_data=True)}
                assert cands_ib["exact-3mib.png"]["status"] == "available"
                assert cands_ib["exact-3mib.png"]["size_bytes"] == MAX_IMAGE_BYTES
                assert (
                    cands_ib["over-3mib.png"]["status"] == "unavailable"
                    and "3 MiB" in cands_ib["over-3mib.png"]["unavailable_reason"]
                )
                assert cands_ib["corrupt.png"]["status"] == "unavailable"
                assert cands_ib["vector.svg"]["status"] == "unavailable"
                assert (
                    cands_ib["link.png"]["status"] == "unavailable"
                    and "symlink" in cands_ib["link.png"]["unavailable_reason"].lower()
                )
                assert (
                    cands_ib["missing.png"]["status"] == "unavailable"
                    and "missing" in cands_ib["missing.png"]["unavailable_reason"].lower()
                )

                # ------------------------------------------------------------------
                # 6. Serialized publication preserves completed cleanup & failure isolation
                # ------------------------------------------------------------------
                # Late publication with stale cleanup_status="pending" cannot revert completed cleanup in DB
                stale_facts = json.loads(json.dumps(fr_mr["recorded_facts"]))
                assert stale_facts["integration"]["cleanup_status"] == "pending"
                late_doc, _late_meta = publish_final_report_document(
                    tref_mr,
                    status="ready",
                    revision=3,
                    recorded_facts=stale_facts,
                    candidates=[],
                    narrative={
                        "summary": "Merged cleanly via PR #42 and verified.",
                        "scope_note": None,
                        "changes_narrative": "Implemented mr-flow fixture.",
                        "screenshots": [],
                        "screenshots_note": "No screenshots selected.",
                        "decisions_and_rounds_narrative": "No follow-up rounds.",
                        "limitations_summary": "No limitations recorded.",
                        "caveats": [],
                    },
                    mode="agent",
                    generated_at="2026-12-16T10:30:00Z",
                    generation_id=gen_id_mr,
                )
                assert late_doc["sections"][7]["cleanup_status"] == "completed", "late publication must not revert cleanup!"
                assert late_doc["sections"][7]["cleanup_pending"] == []

                # Preparation failure is isolated from closure and pruning
                run_cli(
                    ["task", "start", "prep-fail", "--goal", "Test isolated prep failure", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                )
                tref_pf = store.resolve_task_ref(repo, task_id="prep-fail")
                with store.mutate_state(tref_pf) as st:
                    st["status"] = "cancelled"
                    st["outcome"] = {
                        "kind": "cancelled",
                        "stage": "clarify",
                        "by": "alice",
                        "reason": "superseded",
                        "at": "2026-12-16T11:00:00Z",
                    }
                pf_res = finalize_closed_task(
                    tref_pf,
                    store.load_state(tref_pf),
                    pre_cleanup_snapshot={"ok": False, "error": f"disk error at {tmp_path}/secret/file.png"},
                )
                assert pf_res["report_path"].is_file(), "report.md must still be written when final-report prep fails"
                assert pf_res["final_report_status"] == "failed"
                assert str(tmp_path) not in (pf_res["final_report_error"] or ""), "error must be sanitized"
                pf_doc = json.loads((tref_pf.task_dir / FINAL_REPORT_FILENAME).read_text(encoding="utf-8"))
                assert pf_doc["status"] == "failed" and pf_doc["error"]
                assert not find_local_paths(json.dumps(pf_doc), forbidden_roots=[str(tmp_path), str(sdir), str(repo)])

                # ------------------------------------------------------------------
                # 7. Conflicting no-ff merge creates NO report; successful no-ff DOES
                # ------------------------------------------------------------------
                tref_nf, _rev_nf, _land_nf = advance_to_finish(repo, sdir, "noff-merge", how="no-ff")
                # Introduce a conflicting commit on main
                (repo / "app.txt").write_text("conflicting main change\n", encoding="utf-8")
                git_run(["add", "app.txt"], cwd=repo)
                git_run(["commit", "-m", "conflict on main"], cwd=repo)
                bad_nf = run_cli(["finish", "apply", "noff-merge", "--json"], cwd=repo, state_dir=sdir)
                assert bad_nf.returncode != 0, "conflicting no-ff merge must fail"
                assert not (tref_nf.task_dir / FINAL_REPORT_FILENAME).exists(), "failed merge must not create final-report.json"
                assert db.get_final_report_meta(tref_nf.pk) is None, "failed merge must not create report job"

                # Reset main back one commit so no-ff succeeds cleanly
                git_run(["reset", "--hard", "HEAD~1"], cwd=repo)
                ok_nf = json.loads(
                    run_cli(["finish", "apply", "noff-merge", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
                )
                assert ok_nf["status"] == "merged"
                fr_nf = json.loads((tref_nf.task_dir / FINAL_REPORT_FILENAME).read_text(encoding="utf-8"))
                assert fr_nf["status"] == "pending"
                assert fr_nf["recorded_facts"]["integration"]["mode"] == "no-ff"
                assert fr_nf["recorded_facts"]["integration"]["merge_sha_known"] is True
                retro = (tref_nf.task_dir / "report.md").read_text().split("## Project settings to consider")[1]
                assert "executors.implementer" in retro and "repeated-fixture-model" in retro
                assert "finish.delete_backups" in retro and "finish.how" not in retro
                assert "`ff-merge`" in retro and "`noff-merge`" in retro
                assert "repeated-fixture-model" not in json.dumps(fr_nf)
                assert b"repeated-fixture-model" not in tref_nf.project.config_path.read_bytes()

                # Prune expired briefs/ and logs/ -> BOTH report.md and final-report.json survive!
                (tref_can.task_dir / "briefs").mkdir(exist_ok=True)
                (tref_can.task_dir / "briefs" / "old.md").write_text("ephemeral", encoding="utf-8")
                (tref_can.task_dir / "logs").mkdir(exist_ok=True)
                (tref_can.task_dir / "logs" / "old.log").write_text("ephemeral", encoding="utf-8")
                with db.transaction() as conn:
                    conn.execute("UPDATE tasks SET updated_at = '2020-01-01T00:00:00Z' WHERE pk = ?", (tref_can.pk,))
                pruned = prune_expired_ephemeral_files(retention_days=30)
                assert any(p["task_id"] == "cancel-proto" for p in pruned), pruned
                assert not (tref_can.task_dir / "briefs").exists()
                assert not (tref_can.task_dir / "logs").exists()
                assert (tref_can.task_dir / "report.md").is_file()
                assert (tref_can.task_dir / FINAL_REPORT_FILENAME).is_file()
            finally:
                stop_test_runtime(repo, sdir)


if __name__ == "__main__":
    unittest.main()
