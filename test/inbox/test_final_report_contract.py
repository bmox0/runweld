"""Phase 1: Portable final report contract, offline schema, read-only validation,
shared assembler, and secondary `reporter` executor role resolution.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

from cli_helpers import BIN_RUNWELD, clean_env, init_factory, init_state_env, make_repo, onboard_repo, run_cli

from runweld.core.final_report import (
    FINAL_REPORT_SCHEMA_VERSION,
    MAX_CHANGES_NARRATIVE_CHARS,
    MAX_DECISIONS_NARRATIVE_CHARS,
    MAX_LIMITATIONS_SUMMARY_CHARS,
    MAX_SCREENSHOTS_NOTE_CHARS,
    SCREENSHOT_KINDS,
    assemble_final_report,
    redact_report_secrets,
    sanitize_text,
    validate_final_report,
    validate_reporter_narrative,
    validate_screenshot_entry,
)
from runweld.core.schema import NAMED_AGENT_ROLES, SCHEMA_VERSION, resolve_role_executor
from runweld.state import connection as state_conn
from runweld.state import db, store


def make_png(width: int = 1, height: int = 1) -> bytes:
    """Create a minimal valid PNG byte payload."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" + b"\xff\x00\x00" * width
    idat = zlib.compress(raw * height)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def make_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def make_webp() -> bytes:
    body = b"WEBP" + b"VP8 " + struct.pack("<I", 4) + b"\x00\x00\x00\x00"
    return b"RIFF" + struct.pack("<I", len(body)) + body


def make_candidate(
    cid: str,
    name: str,
    raw: bytes | None,
    *,
    mime_type: str | None = "image/png",
    status: str = "available",
    source_case: str | None = "Done 1",
    unavailable_reason: str | None = None,
) -> dict:
    if status == "available":
        assert raw is not None
        return {
            "id": cid,
            "name": name,
            "status": "available",
            "source_case": source_case,
            "unavailable_reason": None,
            "mime_type": mime_type,
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }
    return {
        "id": cid,
        "name": name,
        "status": "unavailable",
        "source_case": source_case,
        "unavailable_reason": unavailable_reason or "File missing at closure",
        "mime_type": None,
        "size_bytes": None,
        "sha256": None,
        "data_base64": None,
    }


def sample_recorded_facts(
    *,
    goal: str = "Ship portable final reports",
    outcome: str = "merged",
    stage: str = "finish",
    mode: str | None = "ff-only",
    target: str | None = "main",
    branch: str | None = "runweld/rep-check",
    merge_sha: str | None = "abcdef1234567890abcdef1234567890abcdef12",
    merge_sha_known: bool = True,
    request_url: str | None = None,
    cleanup_status: str = "completed",
    cleanup_pending: list[str] | None = None,
    by: str | None = None,
    reason: str | None = None,
    at: str | None = "2026-12-16T10:00:00Z",
) -> dict:
    return {
        "goal": goal,
        "phases": [
            {
                "id": 1,
                "title": "Contract and validation",
                "status": "done",
                "summary": "Added portable final report schema and validator",
                "commits": ["1111111222222233333334444444555555566666"],
            }
        ],
        "commits": [
            {
                "sha": "1111111222222233333334444444555555566666",
                "subject": "feat: add portable final report contract",
                "phase_id": 1,
            }
        ],
        "decisions": [
            {
                "question": "How should section order be encoded?",
                "answer": "Ordered array of nine section objects",
                "why": "Preserves canonical order independently of JSON parser behavior",
                "source": "plan",
            }
        ],
        "rounds": [
            {
                "id": 1,
                "source": "judge",
                "status": "done",
                "summary": "Tightened base64 magic-byte verification",
            }
        ],
        "commands": [
            {
                "command": "scripts/check",
                "in_full": True,
                "in_required": True,
                "status": "passed",
                "exit_code": 0,
                "detail": "0 findings",
            },
            {
                "command": "scripts/test",
                "in_full": True,
                "in_required": True,
                "status": "passed",
                "exit_code": 0,
                "detail": "all green",
            },
        ],
        "done_cases": [
            {
                "id": "1",
                "label": "Inspect schema offline",
                "status": "passed",
                "detail": "Schema matched all nine sections",
                "attachment_unavailable": False,
                "attachment_note": None,
            },
            {
                "id": "2",
                "label": "Verify on physical phone",
                "status": "not_reached",
                "detail": "No physical device attached on CI host",
                "attachment_unavailable": False,
                "attachment_note": None,
            },
        ],
        "limitations": [
            {
                "kind": "unreached_case",
                "title": "Done 2: Verify on physical phone",
                "detail": "No physical device attached on CI host",
                "source": "2",
            }
        ],
        "integration": {
            "outcome": outcome,
            "at": at,
            "stage": stage,
            "mode": mode,
            "target": target,
            "branch": branch,
            "merge_sha": merge_sha,
            "merge_sha_known": merge_sha_known,
            "request_url": request_url,
            "cleanup_status": cleanup_status,
            "cleanup_pending": list(cleanup_pending or []),
            "by": by,
            "reason": reason,
        },
        "stats": {
            "elapsed_seconds": 420,
            "agent_seconds": 180,
            "tokens": {
                "input": 12000,
                "cached": 3000,
                "output": 2500,
                "total": 14500,
            },
            "counts": {
                "phases": 1,
                "cycles": 1,
                "rounds": 1,
                "attempts": 4,
            },
            "models": ["openai/gpt-5", "openai/gpt-5-mini"],
        },
    }


def sample_narrative(screenshot_ids: list[tuple[str, str]] | None = None) -> dict:
    shots = [
        {"id": sid, "caption": cap}
        for sid, cap in (screenshot_ids if screenshot_ids is not None else [("shot-1", "Desktop view after changes")])
    ]
    return {
        "summary": "This task shipped the portable final report contract and offline validator. All configured checks passed and the branch merged cleanly.",
        "scope_note": None,
        "changes_narrative": "Added the versioned nine-section final report schema, strict validator, and offline CLI inspection commands.",
        "screenshots": shots,
        "screenshots_note": None if shots else "No screenshots were selected for this report.",
        "decisions_and_rounds_narrative": "One judge round tightened image payload verification before merge.",
        "limitations_summary": "Physical phone verification could not be reached on this host.",
        "caveats": [],
    }


class FinalReportContractTests(unittest.TestCase):
    def test_contract_schema_roles_assembler_and_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rw-fr-contract-") as td:
            tmp = Path(td).resolve()
            sdir = init_state_env(tmp)

            # ------------------------------------------------------------------
            # 1. Offline schema command (works with no factory, no DB, no AI CLIs)
            # ------------------------------------------------------------------
            empty_bin = tmp / "empty-bin"
            empty_bin.mkdir()
            py_dir = str(Path(sys.executable).resolve().parent)
            offline_env = {"PATH": f"{empty_bin}:{py_dir}:/usr/bin:/bin"}
            schema_proc = run_cli(
                ["finish", "report", "schema", "--json"],
                cwd=tmp,
                state_dir=tmp / "unused-state",
                env=offline_env,
                check=True,
            )
            schema = json.loads(schema_proc.stdout)
            assert schema["schema_version"] == 1, schema
            assert schema["section_order"] == [
                "summary",
                "goal",
                "changes",
                "screenshots",
                "decisions_and_rounds",
                "checks",
                "limitations",
                "integration",
                "stats",
            ], schema["section_order"]
            assert set(schema["statuses"]) == {"pending", "running", "ready", "failed"}, schema
            assert set(schema["status_requirements"].keys()) == {"pending", "running", "ready", "failed"}, schema
            assert schema["image_limits"]["allowed_mime_types"] == ["image/png", "image/jpeg", "image/webp"], schema
            assert schema["image_limits"]["max_decoded_bytes"] == 3 * 1024 * 1024, schema
            assert schema["image_limits"]["max_caption_chars"] == 500, schema
            assert set(schema["image_limits"]["required_fields"]) == {
                "id",
                "name",
                "caption",
                "status",
                "source_case",
                "unavailable_reason",
                "mime_type",
                "size_bytes",
                "sha256",
                "data_base64",
            }, schema["image_limits"]
            report_phases = schema["sections"]["changes"]["fields"]["phases"]
            assert schema["top_level_fields"]["recorded_facts"]["properties"]["phases"] == report_phases
            phase_item = report_phases["items"]
            assert set(phase_item["required"]) == {"id", "title", "status", "summary", "commits"}
            assert phase_item["additionalProperties"] is False
            assert phase_item["properties"]["waits"]["items"] == {"type": "integer", "minimum": 1}
            assert phase_item["properties"]["waits"]["uniqueItems"] is True
            inbox_schema = json.loads(
                run_cli(
                    ["inbox", "schema", "--json"], cwd=tmp, state_dir=tmp / "unused-state", check=True
                ).stdout
            )
            assert inbox_schema["contract_version"] == 1
            assert inbox_schema["final_report"] == schema
            assert not (tmp / "unused-state" / "runweld.db").exists(), "schema --json must not create state DB"

            # Human-readable schema output also works offline
            schema_txt = run_cli(["finish", "report", "schema"], cwd=tmp, state_dir=tmp / "unused-state", check=True)
            assert "summary" in schema_txt.stdout and "stats" in schema_txt.stdout, schema_txt.stdout

            # ------------------------------------------------------------------
            # 2. Reporter role registration, profiles, precedence and frozen config
            # ------------------------------------------------------------------
            assert len(NAMED_AGENT_ROLES) == 9, NAMED_AGENT_ROLES
            assert "reporter" in NAMED_AGENT_ROLES, NAMED_AGENT_ROLES

            repo = make_repo(tmp)
            fdir = init_factory(tmp, "work", state_dir=sdir)
            onboard_repo(repo, factory_name="work", state_dir=sdir)

            # Select a second profile at project scope and check cross-provider validation.
            run_cli(
                [
                    "profile",
                    "add",
                    "beta",
                    "--factory",
                    "work",
                    "--primary",
                    "claude-4-opus",
                    "--primary-provider",
                    "anthropic",
                    "--primary-effort",
                    "high",
                    "--secondary",
                    "claude-4-sonnet",
                    "--secondary-provider",
                    "anthropic",
                ],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            run_cli(["profile", "use", "beta", "--project", "--json"], cwd=repo, state_dir=sdir, check=True)

            # Override reviewer at project scope to a different provider without model -> must NOT leak claude-4-sonnet and MUST fail validation
            proj_toml = fdir / "projects" / repo.name / "project.toml"
            proj_before = proj_toml.read_text(encoding="utf-8")
            proj_toml.write_text(
                proj_before + '\n[executors.reviewer]\nprovider = "codex"\n',
                encoding="utf-8",
            )
            bad_start = run_cli(
                ["task", "start", "roles-bad", "--goal", "Check leak guard", "--json"], cwd=repo, state_dir=sdir
            )
            assert (
                bad_start.returncode != 0
                and "without setting model" in bad_start.stderr
                and "reviewer" in bad_start.stderr
            ), bad_start.stderr
            assert resolve_role_executor(
                {
                    "tiers": {
                        "primary": {"provider": "anthropic", "model": "claude-4-opus", "effort": "high"},
                        "secondary": {"provider": "anthropic", "model": "claude-4-sonnet"},
                    },
                    "executors": {"reviewer": {"provider": "codex"}},
                },
                "reviewer",
            ) == {"provider": "codex"}

            # With explicit model on the cross-provider override, all 9 roles resolve cleanly
            proj_toml.write_text(
                proj_before + '\n[executors.reviewer]\nprovider = "codex"\nmodel = "gpt-5.4"\n',
                encoding="utf-8",
            )

            run_cli(
                ["task", "start", "roles-check", "--goal", "Check nine roles", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            ex1 = json.loads(
                run_cli(["task", "executors", "roles-check", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert set(ex1["roles"].keys()) == set(NAMED_AGENT_ROLES), ex1["roles"]
            assert len(ex1["roles"]) == 9, ex1["roles"]
            assert ex1["roles"]["reporter"] == {
                "provider": "anthropic",
                "model": "claude-4-sonnet",
            }, ex1["roles"]["reporter"]
            assert ex1["roles"]["reviewer"] == {"provider": "codex", "model": "gpt-5.4"}, ex1["roles"]["reviewer"]

            # Project and task exceptions override the factory preset's Secondary assignment.
            fac_toml = fdir / "factory.toml"
            proj_toml.write_text(
                proj_toml.read_text(encoding="utf-8")
                + '\n[executors.reporter]\nprovider = "project-prov"\nmodel = "project-rep"\n',
                encoding="utf-8",
            )
            run_cli(
                ["task", "start", "prec-proj", "--goal", "Project reporter", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            ex_proj = json.loads(
                run_cli(["task", "executors", "prec-proj", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert ex_proj["roles"]["reporter"] == {
                "provider": "project-prov",
                "model": "project-rep",
            }, ex_proj["roles"]["reporter"]

            # Task override in run.toml (replacing inherited project reporter override), then freeze via plan approval
            t_task = json.loads(
                run_cli(
                    ["task", "start", "prec-task", "--goal", "Task reporter", "--json"],
                    cwd=repo,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            tdir_task = Path(t_task["task_dir"])
            run_cfg_task, _ = store.read_task_run_toml(tdir_task)
            run_cfg_task["executors"]["reporter"] = {"provider": "task-prov", "model": "task-rep", "effort": "low"}
            store.write_task_run_toml(tdir_task, run_cfg_task)
            ex_task = json.loads(
                run_cli(["task", "executors", "prec-task", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert ex_task["roles"]["reporter"] == {
                "provider": "task-prov",
                "model": "task-rep",
                "effort": "low",
            }, ex_task["roles"]["reporter"]

            # Freeze task config (simulating plan approve snapshot in state) and mutate factory + project
            tref_task = store.resolve_task_ref(repo, task_id="prec-task")
            with store.mutate_state(tref_task) as st:
                cfg, _used = store.read_task_run_toml(tref_task.task_dir, fallback=st.get("run"))
                st["run"] = cfg
                st["plan"]["approved"] = {
                    "by": "Oleg",
                    "words": "approved",
                    "at": "2026-12-16T09:00:00Z",
                    "revision": "rev-1",
                }
            fac_toml.write_text(
                fac_toml.read_text(encoding="utf-8").replace("claude-4-sonnet", "changed-secondary"),
                encoding="utf-8",
            )
            proj_toml.write_text(
                proj_toml.read_text(encoding="utf-8").replace("project-rep", "changed-project-rep"),
                encoding="utf-8",
            )
            ex_frozen = json.loads(
                run_cli(["task", "executors", "prec-task", "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert ex_frozen["roles"]["reporter"] == {
                "provider": "task-prov",
                "model": "task-rep",
                "effort": "low",
            }, ex_frozen["roles"]["reporter"]

            # ------------------------------------------------------------------
            # 3. Shared assembler & validator tests (all 4 statuses + strict rules)
            # ------------------------------------------------------------------
            png_bytes = make_png()
            jpg_bytes = make_jpeg()
            webp_bytes = make_webp()

            candidates = [
                make_candidate("shot-1", "desktop.png", png_bytes, mime_type="image/png", source_case="Done 1"),
                make_candidate("shot-2", "mobile.jpg", jpg_bytes, mime_type="image/jpeg", source_case=None),
                make_candidate("shot-3", "hero.webp", webp_bytes, mime_type="image/webp", source_case="Done 1"),
                make_candidate(
                    "shot-miss",
                    "missing.png",
                    None,
                    status="unavailable",
                    source_case="Done 2",
                    unavailable_reason="Capture file missing",
                ),
            ]
            facts = sample_recorded_facts()
            narrative = sample_narrative(
                [
                    ("shot-1", "A" * 500),  # exact 500-char boundary
                    ("shot-2", "Standalone artifact without a Done case"),
                    ("shot-3", "WebP hero view"),
                    ("shot-miss", "Missing capture preserved with reason"),
                ]
            )

            ready_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=facts,
                candidates=candidates,
                narrative=narrative,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            assert ready_doc["schema_version"] == FINAL_REPORT_SCHEMA_VERSION
            assert ready_doc["status"] == "ready"
            assert [s["id"] for s in ready_doc["sections"]] == schema["section_order"]
            assert validate_final_report(ready_doc, expected_facts=facts, candidates=candidates) == []

            malformed = copy.deepcopy(ready_doc)
            malformed["sections"][6]["items"] = 1
            errors = validate_final_report(malformed, expected_facts=facts)
            assert "sections[6].items: must be a list" in errors, errors

            # Exact 3 MiB boundary PNG succeeds
            three_mib_payload = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (3 * 1024 * 1024 - 8))
            assert len(three_mib_payload) == 3 * 1024 * 1024
            cand_3m = [make_candidate("shot-3m", "big.png", three_mib_payload, mime_type="image/png")]
            doc_3m = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=facts,
                candidates=cand_3m,
                narrative=sample_narrative([("shot-3m", "Exactly 3 MiB")]),
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            assert validate_final_report(doc_3m, expected_facts=facts, candidates=cand_3m) == []

            # Pending, running, failed statuses assemble and validate cleanly
            pending_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=facts,
                candidates=candidates,
                narrative=None,
                status="pending",
                revision=1,
            )
            assert validate_final_report(pending_doc, expected_facts=facts) == []

            graph_facts = copy.deepcopy(facts)
            root = {**graph_facts["phases"][0], "waits": []}
            graph_facts["phases"] = [
                {**root, "id": 10, "waits": [20, 1], "commits": []},
                root,
                {**root, "id": 20, "waits": [1], "commits": []},
            ]
            for template, status in [(ready_doc, "ready"), (pending_doc, "pending")]:
                graph_doc = assemble_final_report(
                    task_id=template["task_id"],
                    project=template["project"],
                    recorded_facts=graph_facts,
                    candidates=candidates,
                    narrative=narrative if status == "ready" else None,
                    status=status,
                    revision=1,
                    mode=template["mode"],
                    generated_at=template["generated_at"],
                )
                phases_key = "sections[2].phases" if status == "ready" else "recorded_facts.phases"
                for mutate, diagnostic in [
                    (lambda rows: rows[1].pop("waits"), "waits"),
                    (lambda rows: rows[1].update(waits=None), "waits"),
                    (lambda rows: rows[1].update(waits=[True]), "positive integer"),
                    (lambda rows: rows[1].update(waits=[0]), "positive integer"),
                    (lambda rows: rows[1].update(waits=[1]), "itself"),
                    (lambda rows: rows[1].update(waits=[99]), "unknown prerequisite"),
                    (lambda rows: rows[1].update(waits=[20, 20]), "duplicate"),
                    (lambda rows: rows[1].update(waits=[10]), "acyclic"),
                    (lambda rows: rows[1].update(id=10), "duplicate phase ID"),
                    (lambda rows: rows[1].update(id=True), ".id"),
                    (lambda rows: rows[1].update(id=0), ".id"),
                    (lambda rows: rows[1].update(extra="unrecorded"), "extra"),
                    (lambda rows: rows[0].update(waits=[20]), None),
                ]:
                    changed = copy.deepcopy(graph_doc)
                    phases = changed["sections"][2]["phases"] if status == "ready" else changed["recorded_facts"]["phases"]
                    assert phases == graph_facts["phases"]
                    mutate(phases)
                    errors = validate_final_report(changed)
                    if diagnostic is None:
                        assert errors == [], errors
                        errors = validate_final_report(changed, expected_facts=graph_facts)
                        diagnostic = "match recorded facts"
                    assert any(error.startswith(phases_key) and diagnostic in error for error in errors), errors

            running_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=facts,
                candidates=candidates,
                narrative=None,
                status="running",
                revision=2,
            )
            assert validate_final_report(running_doc, expected_facts=facts) == []

            failed_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=facts,
                candidates=candidates,
                narrative=None,
                status="failed",
                revision=3,
                error="Reporter exited with code 1; run `runweld finish report rep-check` to retry.",
            )
            assert validate_final_report(failed_doc, expected_facts=facts) == []

            # Assembler rejects invented candidate ID, extra narrative field, overlong caption, local path
            for bad_label, bad_narr in [
                ("invented-candidate", sample_narrative([("does-not-exist", "Fake")])),
                ("overlong-caption", sample_narrative([("shot-1", "X" * 501)])),
                ("extra-field", {**sample_narrative(), "extra_key": "nope"}),
                ("local-path", {**sample_narrative(), "summary": "See /Users/alice/secret/file.py for details."}),
            ]:
                try:
                    assemble_final_report(
                        task_id="rep-check",
                        project=f"work/{repo.name}",
                        recorded_facts=facts,
                        candidates=candidates,
                        narrative=bad_narr,
                        status="ready",
                        revision=1,
                        mode="agent",
                        generated_at="2026-12-16T10:05:00Z",
                    )
                except Exception as exc:
                    assert str(exc), f"expected diagnostic for {bad_label}"
                else:
                    raise AssertionError(f"assembler should have rejected {bad_label}")

            # ------------------------------------------------------------------
            # 4. `runweld finish report check <id>` on valid & tampered fixtures
            # ------------------------------------------------------------------
            run_cli(
                ["task", "start", "rep-check", "--goal", "Ship portable final reports", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref_chk = store.resolve_task_ref(repo, task_id="rep-check")
            with store.mutate_state(tref_chk) as st:
                st["stage"] = "finish"
                st["status"] = "merged"
                st["finish"]["merged_at"] = "2026-12-16T10:00:00Z"
                st["finish"]["merged_commit"] = "abcdef1234567890abcdef1234567890abcdef12"
                st["finish"]["cleanup_pending"] = []
            state_before = store.load_state(tref_chk)

            report_file = tref_chk.task_dir / "final-report.json"

            # Missing file -> nonzero exit with clear error
            miss_proc = run_cli(["finish", "report", "check", "rep-check", "--json"], cwd=repo, state_dir=sdir)
            assert miss_proc.returncode != 0, miss_proc.stdout
            miss_out = json.loads(miss_proc.stdout)
            assert miss_out["valid"] is False and miss_out["errors"], miss_out

            # Write valid ready report -> exit 0, state unchanged
            report_file.write_text(json.dumps(ready_doc, indent=2), encoding="utf-8")
            ok_proc = run_cli(
                ["finish", "report", "check", "rep-check", "--json"], cwd=repo, state_dir=sdir, check=True
            )
            ok_out = json.loads(ok_proc.stdout)
            assert ok_out["valid"] is True and ok_out["errors"] == [], ok_out
            assert store.load_state(tref_chk) == state_before, "finish report check must be strictly read-only"

            # Also works via --stdin without modifying the on-disk file
            stdin_proc = subprocess.run(
                [str(BIN_RUNWELD), "finish", "report", "check", "rep-check", "--stdin", "--json"],
                cwd=str(repo),
                env=clean_env(state_dir=sdir),
                input=json.dumps(ready_doc),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert stdin_proc.returncode == 0, stdin_proc.stderr
            assert json.loads(stdin_proc.stdout)["valid"] is True

            # Tampering cases: every single one MUST fail with nonzero exit and a specific diagnostic
            def assert_tampered(name: str, mutator, expected_substr: str) -> None:
                doc = copy.deepcopy(ready_doc)
                mutator(doc)
                report_file.write_text(json.dumps(doc), encoding="utf-8")
                proc = run_cli(["finish", "report", "check", "rep-check", "--json"], cwd=repo, state_dir=sdir)
                assert proc.returncode != 0, f"{name}: expected nonzero exit, got 0 ({proc.stdout})"
                out = json.loads(proc.stdout)
                assert out["valid"] is False, f"{name}: {out}"
                joined = " | ".join(out["errors"]).lower()
                assert expected_substr.lower() in joined, f"{name}: expected {expected_substr!r} in {joined!r}"

            # Missing section
            assert_tampered("missing-section", lambda d: d["sections"].pop(), "section")
            # Reordered sections
            assert_tampered("reordered-sections", lambda d: d["sections"].reverse(), "order")
            # Extra section
            assert_tampered(
                "extra-section", lambda d: d["sections"].append({"id": "bonus", "title": "Bonus"}), "section"
            )
            # Extra top-level field
            assert_tampered("extra-top-field", lambda d: d.__setitem__("unexpected", 123), "unexpected")
            # Extra section field
            assert_tampered("extra-section-field", lambda d: d["sections"][0].__setitem__("extra", "x"), "extra")
            # Invalid type (bool where int expected)
            assert_tampered("bool-as-int", lambda d: d.__setitem__("revision", True), "revision")
            # Local path in summary
            assert_tampered(
                "local-path-posix",
                lambda d: d["sections"][0].__setitem__("text", "Saved in /Users/olegato/foo.txt"),
                "local path",
            )
            # Local path with tilde
            assert_tampered(
                "local-path-tilde",
                lambda d: d["sections"][2].__setitem__("narrative", "Edited ~/.local/state/runweld/x"),
                "local path",
            )
            # Local path with file://
            assert_tampered(
                "local-path-file-uri",
                lambda d: d["sections"][4].__setitem__("narrative", "See file:///tmp/report.json"),
                "local path",
            )
            # Local path Windows
            assert_tampered(
                "local-path-win",
                lambda d: d["sections"][6].__setitem__("summary", "Check C:\\Users\\dev\\repo"),
                "local path",
            )
            # Overlong caption (501 chars)
            assert_tampered(
                "overlong-caption",
                lambda d: d["sections"][3]["items"][0].__setitem__("caption", "C" * 501),
                "caption",
            )
            # Malformed base64
            assert_tampered(
                "bad-base64",
                lambda d: d["sections"][3]["items"][0].__setitem__("data_base64", "!!!not-base64!!!"),
                "base64",
            )
            # Mismatched MIME (PNG bytes declared as image/jpeg)
            assert_tampered(
                "mime-mismatch",
                lambda d: d["sections"][3]["items"][0].__setitem__("mime_type", "image/jpeg"),
                "mime",
            )
            # Mismatched size_bytes
            assert_tampered(
                "size-mismatch", lambda d: d["sections"][3]["items"][0].__setitem__("size_bytes", 99999), "size_bytes"
            )
            # Mismatched sha256
            assert_tampered(
                "sha-mismatch", lambda d: d["sections"][3]["items"][0].__setitem__("sha256", "0" * 64), "sha256"
            )
            # Oversized image (3 MiB + 1 byte)
            oversized = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (3 * 1024 * 1024 - 7))
            assert len(oversized) == 3 * 1024 * 1024 + 1

            def _set_oversized(d):
                item = d["sections"][3]["items"][0]
                item["size_bytes"] = len(oversized)
                item["sha256"] = hashlib.sha256(oversized).hexdigest()
                item["data_base64"] = base64.b64encode(oversized).decode("ascii")

            assert_tampered("oversized-image", _set_oversized, "3 mib")
            # Unavailable entry carrying payload
            assert_tampered(
                "unavailable-with-payload",
                lambda d: d["sections"][3]["items"][3].__setitem__("mime_type", "image/png"),
                "unavailable",
            )
            # Altered deterministic outcome (merged -> cancelled)
            assert_tampered("altered-outcome", lambda d: d["sections"][7].__setitem__("outcome", "cancelled"), "outcome")
            # Altered deterministic goal
            assert_tampered("altered-goal", lambda d: d["sections"][1].__setitem__("original", "Different goal"), "goal")
            # Altered deterministic merge SHA
            assert_tampered("altered-merge-sha", lambda d: d["sections"][7].__setitem__("merge_sha", "0" * 40), "merge_sha")
            # Status-specific violation: ready with error
            assert_tampered("ready-with-error", lambda d: d.__setitem__("error", "boom"), "error")

            # Status-specific violation: failed without error
            def _set_failed_no_err(d):
                d["status"] = "failed"
                d["sections"] = None
                d["generated_at"] = None
                d["mode"] = None
                d["recorded_facts"] = facts
                d["error"] = None

            assert_tampered("failed-no-error", _set_failed_no_err, "error")

            # Validator also catches altered deterministic facts (invented commit, dropped unreached case, altered stats)
            bad_commit_doc = copy.deepcopy(ready_doc)
            bad_commit_doc["sections"][2]["commits"].append(
                {"sha": "deadbeefdeadbeef", "subject": "invented", "phase_id": 1}
            )
            errs = validate_final_report(bad_commit_doc, expected_facts=facts, candidates=candidates)
            assert any("commits" in e.lower() for e in errs), errs

            bad_stats_doc = copy.deepcopy(ready_doc)
            bad_stats_doc["sections"][8]["tokens"]["total"] = 999999
            errs = validate_final_report(bad_stats_doc, expected_facts=facts, candidates=candidates)
            assert any("stats" in e.lower() for e in errs), errs

            bad_shot_doc = copy.deepcopy(ready_doc)
            bad_shot_doc["sections"][3]["items"][0]["id"] = "invented-shot"
            errs = validate_final_report(bad_shot_doc, expected_facts=facts, candidates=candidates)
            assert any("candidate" in e.lower() or "invented-shot" in e.lower() for e in errs), errs

            # State still untouched after all checks
            assert store.load_state(tref_chk) == state_before, "finish report check mutated state"

            # ------------------------------------------------------------------
            # 5. Phase 2 v1 contract: Build Report, title, commit diffs, narratives, secrets
            # ------------------------------------------------------------------
            assert schema["sections"]["changes"]["title"] == "Build Report", schema["sections"]["changes"]
            assert schema["sections"]["changes"]["fields"]["title"] == {"const": "Build Report"}
            assert schema["top_level_fields"]["title"]["required"] is False
            assert schema["top_level_fields"]["title"]["max_chars"] == 100
            assert schema["top_level_fields"]["recorded_facts"]["properties"]["title"]["max_chars"] == 100
            report_commits = schema["sections"]["changes"]["fields"]["commits"]
            assert schema["top_level_fields"]["recorded_facts"]["properties"]["commits"] == report_commits
            commit_props = report_commits["items"]["properties"]
            assert commit_props["round_id"] == {"type": "integer", "minimum": 1, "nullable": True}
            assert commit_props["files"]["items"]["properties"]["status"]["enum"] == [
                "added",
                "modified",
                "deleted",
                "renamed",
                "copied",
                "type_changed",
            ]
            assert schema["narrative_response"]["limits"]["changes_narrative"]["max_chars"] == 600
            assert schema["narrative_response"]["limits"]["decisions_and_rounds_narrative"]["max_chars"] == 400
            assert schema["narrative_response"]["limits"]["decisions_and_rounds_narrative"]["nullable"] is True
            assert schema["narrative_response"]["limits"]["limitations_summary"]["max_chars"] == 400
            assert schema["narrative_response"]["limits"]["limitations_summary"]["nullable"] is True
            assert schema["narrative_response"]["limits"]["screenshots_note"]["max_chars"] == 240
            assert schema["narrative_response"]["limits"]["screenshots_note"]["nullable"] is True
            assert schema["portability"]["forbids_local_secrets"] is True

            # Ready report uses Build Report and rejects legacy "What Changed"
            assert ready_doc["sections"][2]["title"] == "Build Report"
            assert_tampered(
                "wrong-changes-title",
                lambda d: d["sections"][2].__setitem__("title", "What Changed"),
                "Build Report",
            )

            # Optional short task title (<= 100 chars single-line) on ready and non-ready reports
            titled_facts = copy.deepcopy(facts)
            titled_facts["title"] = "Ship portable final reports"
            titled_ready = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=titled_facts,
                candidates=candidates,
                narrative=narrative,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            assert titled_ready["title"] == "Ship portable final reports"
            assert validate_final_report(titled_ready, expected_facts=titled_facts, candidates=candidates) == []

            titled_pending = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=titled_facts,
                candidates=candidates,
                narrative=None,
                status="pending",
                revision=1,
            )
            assert titled_pending["title"] == "Ship portable final reports"
            assert validate_final_report(titled_pending, expected_facts=titled_facts) == []

            # Reject bad titles and altered title vs recorded facts
            for bad_title, expected_err in [
                ("T" * 101, "100"),
                ("Line 1\nLine 2", "single-line"),
                ("   ", "single-line"),
                (None, "single-line"),
                ("Fix /Users/alice/app.py", "local path"),
            ]:
                bad_doc = copy.deepcopy(titled_ready)
                bad_doc["title"] = bad_title
                errs = validate_final_report(bad_doc)
                assert any(expected_err.lower() in e.lower() for e in errs), (bad_title, errs)

            altered_title_doc = copy.deepcopy(titled_ready)
            altered_title_doc["title"] = "Different short title"
            errs = validate_final_report(altered_title_doc, expected_facts=titled_facts)
            assert any("title" in e.lower() and "recorded facts" in e.lower() for e in errs), errs

            mismatched_pending = copy.deepcopy(titled_pending)
            mismatched_pending["title"] = "Out of sync"
            errs = validate_final_report(mismatched_pending)
            assert any("title" in e.lower() for e in errs), errs

            # Commits with round_id and full per-file diffs (all statuses, binary, large uncapped patch)
            big_patch = "--- /dev/null\n+++ b/src/large.txt\n@@ -0,0 +1,2000 @@\n" + ("+line of text\n" * 2000)
            diff_facts = copy.deepcopy(titled_facts)
            diff_facts["commits"] = [
                {
                    "sha": "1111111222222233333334444444555555566666",
                    "subject": "feat: add large text, rename, and png",
                    "phase_id": 1,
                    "round_id": None,
                    "files": [
                        {
                            "path": "src/large.txt",
                            "old_path": None,
                            "status": "added",
                            "additions": 2000,
                            "deletions": 0,
                            "binary": False,
                            "patch": big_patch,
                        },
                        {
                            "path": "assets/logo.png",
                            "old_path": None,
                            "status": "added",
                            "additions": 0,
                            "deletions": 0,
                            "binary": True,
                            "patch": None,
                        },
                        {
                            "path": "src/new_name.py",
                            "old_path": "src/old_name.py",
                            "status": "renamed",
                            "additions": 1,
                            "deletions": 1,
                            "binary": False,
                            "patch": "--- a/src/old_name.py\n+++ b/src/new_name.py\n@@ -1 +1 @@\n-old\n+new\n",
                        },
                    ],
                },
                {
                    "sha": "aaaaaaa222222233333334444444555555566666",
                    "subject": "fix: round 1 follow-up",
                    "phase_id": None,
                    "round_id": 1,
                    "files": [
                        {
                            "path": "src/copied.py",
                            "old_path": "src/new_name.py",
                            "status": "copied",
                            "additions": 0,
                            "deletions": 0,
                            "binary": False,
                            "patch": "diff --git a/src/new_name.py b/src/copied.py\n",
                        },
                        {
                            "path": "src/link",
                            "old_path": None,
                            "status": "type_changed",
                            "additions": 1,
                            "deletions": 1,
                            "binary": False,
                            "patch": "--- a/src/link\n+++ b/src/link\n@@ -1 +1 @@\n-a\n+b\n",
                        },
                        {
                            "path": "src/removed.py",
                            "old_path": None,
                            "status": "deleted",
                            "additions": 0,
                            "deletions": 3,
                            "binary": False,
                            "patch": "--- a/src/removed.py\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-1\n-2\n-3\n",
                        },
                    ],
                },
            ]
            diff_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=diff_facts,
                candidates=candidates,
                narrative=narrative,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            assert validate_final_report(diff_doc, expected_facts=diff_facts, candidates=candidates) == []

            # Commit diff validation failures
            for label, mutate_commits, expected_err in [
                ("bad-round-id-zero", lambda c: c[1].__setitem__("round_id", 0), "round_id"),
                ("bad-round-id-bool", lambda c: c[1].__setitem__("round_id", True), "round_id"),
                ("bad-file-status", lambda c: c[0]["files"][0].__setitem__("status", "unknown"), "status"),
                ("binary-with-patch", lambda c: c[0]["files"][1].__setitem__("patch", "diff"), "patch"),
                ("text-with-null-patch", lambda c: c[0]["files"][0].__setitem__("patch", None), "patch"),
                ("rename-without-old-path", lambda c: c[0]["files"][2].__setitem__("old_path", None), "old_path"),
                ("added-with-old-path", lambda c: c[0]["files"][0].__setitem__("old_path", "x.py"), "old_path"),
                ("neg-additions", lambda c: c[0]["files"][0].__setitem__("additions", -1), "additions"),
                (
                    "local-path-in-patch-del-line",
                    lambda c: c[0]["files"][0].__setitem__("patch", "--- a/x\n+++ b/x\n-/Users/alice/secret.py\n"),
                    "local path",
                ),
            ]:
                bad_diff = copy.deepcopy(diff_doc)
                mutate_commits(bad_diff["sections"][2]["commits"])
                errs = validate_final_report(bad_diff)
                assert any(expected_err.lower() in e.lower() for e in errs), (label, errs)

            # Secret redaction and diff-safe local path sanitization
            raw_secret_text = (
                "Authorization: Bearer topsecret123456\n"
                "Header Bearer anothersecret999\n"
                "Raw secret: my-api-key-val and url my-api-key-val%2Fsub\n"
                "+-----BEGIN RSA PRIVATE KEY-----\n"
                "+MIIEowIBAAKCAQEAtokenbody\n"
                "+-----END RSA PRIVATE KEY-----\n"
            )
            redacted = redact_report_secrets(raw_secret_text, "my-api-key-val", "my-api-key-val/sub")
            assert "topsecret123456" not in redacted, redacted
            assert "anothersecret999" not in redacted, redacted
            assert "my-api-key-val" not in redacted, redacted
            assert "MIIEowIBAAKCAQEAtokenbody" not in redacted, redacted
            assert "BEGIN RSA PRIVATE KEY" not in redacted, redacted

            sanitized_diff = sanitize_text(
                "--- /dev/null\n+++ b/src/app.py\n-/Users/alice/secret.py\n-~/dotfile\n",
            )
            assert "/dev/null" in sanitized_diff, sanitized_diff
            assert "/Users/alice" not in sanitized_diff, sanitized_diff
            assert "~/dotfile" not in sanitized_diff, sanitized_diff
            assert "-[local-path]" in sanitized_diff, sanitized_diff

            # Nullable empty-state narratives and exact length boundaries pass
            null_narr = {
                "summary": "Task closed cleanly with no extra decisions or limitations.",
                "scope_note": None,
                "changes_narrative": "C" * MAX_CHANGES_NARRATIVE_CHARS,
                "screenshots": [],
                "screenshots_note": None,
                "decisions_and_rounds_narrative": None,
                "limitations_summary": None,
                "caveats": [],
            }
            assert validate_reporter_narrative(null_narr, candidate_ids=set()) == []
            null_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=titled_facts,
                candidates=[],
                narrative=null_narr,
                status="ready",
                revision=1,
                mode="deterministic",
                generated_at="2026-12-16T10:05:00Z",
            )
            assert null_doc["sections"][3]["note"] is None
            assert null_doc["sections"][4]["narrative"] is None
            assert null_doc["sections"][6]["summary"] is None
            assert validate_final_report(null_doc, expected_facts=titled_facts, candidates=[]) == []

            boundary_narr = {
                **null_narr,
                "screenshots_note": "S" * MAX_SCREENSHOTS_NOTE_CHARS,
                "decisions_and_rounds_narrative": "D" * MAX_DECISIONS_NARRATIVE_CHARS,
                "limitations_summary": "L" * MAX_LIMITATIONS_SUMMARY_CHARS,
            }
            assert validate_reporter_narrative(boundary_narr, candidate_ids=set()) == []

            # Narrative format & length rejections (in both validate_reporter_narrative and validate_final_report)
            for label, field, bad_val, expected_err in [
                ("changes-null", "changes_narrative", None, "changes_narrative"),
                ("changes-overlong", "changes_narrative", "C" * (MAX_CHANGES_NARRATIVE_CHARS + 1), "600"),
                ("changes-newline", "changes_narrative", "Line 1\nLine 2", "newline"),
                ("changes-heading", "changes_narrative", "## Phase 1 summary", "heading"),
                ("changes-bullet-dash", "changes_narrative", "- Phase 1: did X", "bullet"),
                ("changes-bullet-num", "changes_narrative", "1. Phase 1: did X", "bullet"),
                ("changes-bullet-dot", "changes_narrative", "Phase 1 • Phase 2", "bullet"),
                ("decisions-empty", "decisions_and_rounds_narrative", "   ", "decisions_and_rounds_narrative"),
                (
                    "decisions-overlong",
                    "decisions_and_rounds_narrative",
                    "D" * (MAX_DECISIONS_NARRATIVE_CHARS + 1),
                    "400",
                ),
                ("decisions-bullet", "decisions_and_rounds_narrative", "* Chose JSON", "bullet"),
                ("limitations-empty", "limitations_summary", "", "limitations_summary"),
                (
                    "limitations-overlong",
                    "limitations_summary",
                    "L" * (MAX_LIMITATIONS_SUMMARY_CHARS + 1),
                    "400",
                ),
                ("limitations-heading", "limitations_summary", "# Caveats", "heading"),
                ("screenshots-note-overlong", "screenshots_note", "S" * (MAX_SCREENSHOTS_NOTE_CHARS + 1), "240"),
                ("screenshots-note-newline", "screenshots_note", "Note 1\nNote 2", "newline"),
                ("screenshots-note-bullet", "screenshots_note", "- shot 1", "bullet"),
            ]:
                bad_n = {**null_narr, field: bad_val}
                n_errs = validate_reporter_narrative(bad_n, candidate_ids=set())
                assert any(expected_err.lower() in e.lower() for e in n_errs), (label, n_errs)

            # Also verify finish report check rejects bullet-list walls in sections[2].narrative
            assert_tampered(
                "bullet-wall-changes",
                lambda d: d["sections"][2].__setitem__("narrative", "- Phase 1: did A\n- Phase 2: did B"),
                "newline",
            )

            # Secret validation in validate_reporter_narrative, validate_final_report, and assemble_final_report
            bearer_narr = {**null_narr, "summary": "Called API with Authorization: Bearer supersecret_token_1234567890"}
            bearer_narr_errs = validate_reporter_narrative(bearer_narr, candidate_ids=set())
            assert any("bearer" in e.lower() for e in bearer_narr_errs), bearer_narr_errs
            assert all("supersecret_token_1234567890" not in e for e in bearer_narr_errs), bearer_narr_errs

            explicit_sec = "proj-secret-val-9999"
            explicit_narr = {**null_narr, "summary": f"Rotated {explicit_sec} cleanly."}
            explicit_narr_errs = validate_reporter_narrative(
                explicit_narr,
                candidate_ids=set(),
                secrets=[explicit_sec],
            )
            assert any("secret" in e.lower() for e in explicit_narr_errs), explicit_narr_errs
            assert all(explicit_sec not in e for e in explicit_narr_errs), explicit_narr_errs

            # Properly redacted bearer header is accepted (no false positive on [redacted])
            redacted_narr = {**null_narr, "summary": "Called API with Authorization: Bearer [redacted]"}
            assert validate_reporter_narrative(redacted_narr, candidate_ids=set()) == []

            # Ready report with leaked Bearer token in summary or PEM block in commit patch is rejected
            bad_bearer_doc = copy.deepcopy(diff_doc)
            bad_bearer_doc["sections"][0]["text"] = "Authorization: Bearer supersecret_token_1234567890"
            bearer_doc_errs = validate_final_report(bad_bearer_doc)
            assert any("bearer" in e.lower() for e in bearer_doc_errs), bearer_doc_errs

            bad_pem_doc = copy.deepcopy(diff_doc)
            bad_pem_doc["sections"][2]["commits"][0]["files"][0]["patch"] = (
                "-----BEGIN PRIVATE KEY-----\nMIIEowIBAAKCAQEAsecret\n-----END PRIVATE KEY-----\n"
            )
            pem_doc_errs = validate_final_report(bad_pem_doc)
            assert any("private key" in e.lower() for e in pem_doc_errs), pem_doc_errs

            bad_explicit_doc = copy.deepcopy(diff_doc)
            bad_explicit_doc["sections"][0]["text"] = f"Leaked {explicit_sec} in summary"
            explicit_doc_errs = validate_final_report(bad_explicit_doc, secrets=[explicit_sec])
            assert any("secret" in e.lower() for e in explicit_doc_errs), explicit_doc_errs
            assert all(explicit_sec not in e for e in explicit_doc_errs), explicit_doc_errs

            # assemble_final_report scrubs explicit secrets from failed error messages
            failed_sec_doc = assemble_final_report(
                task_id="rep-check",
                project=f"work/{repo.name}",
                recorded_facts=titled_facts,
                status="failed",
                revision=2,
                error=f"Failed using {explicit_sec} and Bearer tok_1234567890abcd",
                secrets=[explicit_sec],
            )
            assert explicit_sec not in (failed_sec_doc["error"] or "")
            assert "tok_1234567890abcd" not in (failed_sec_doc["error"] or "")
            assert validate_final_report(failed_sec_doc, expected_facts=titled_facts, secrets=[explicit_sec]) == []

    def test_final_report_inline_screenshots_kind_contract_and_sqlite_migration(self) -> None:
        import sqlite3

        self.assertEqual(SCREENSHOT_KINDS, ("final", "prototype"))

        with tempfile.TemporaryDirectory(prefix="rw-fr-kind-") as td:
            tmp = Path(td).resolve()
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            init_factory(tmp, "work", state_dir=sdir)
            onboard_repo(repo, factory_name="work", state_dir=sdir)

            # Schema exposes optional_fields and kinds without changing required_fields.
            schema = json.loads(
                run_cli(["finish", "report", "schema", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout
            )
            img_limits = schema["image_limits"]
            self.assertEqual(img_limits["optional_fields"], ["kind"])
            self.assertEqual(img_limits["kinds"], ["final", "prototype"])
            self.assertNotIn("kind", img_limits["required_fields"])

            png_bytes = make_png()
            webp_bytes = make_webp()
            final_cand = make_candidate("shot-1", "final.png", png_bytes, mime_type="image/png", source_case="Done 1")
            proto_cand = {
                **make_candidate("proto-1", "proto.webp", webp_bytes, mime_type="image/webp", source_case=None),
                "kind": "prototype",
            }
            candidates = [final_cand, proto_cand]
            facts = sample_recorded_facts()
            narrative = sample_narrative(
                [
                    ("shot-1", "Final capture"),
                    ("proto-1", "Approved prototype image"),
                ]
            )

            # Newly assembled reports emit `kind` (defaulting legacy candidates without kind to "final").
            ready_doc = assemble_final_report(
                task_id="kind-check",
                project=f"work/{repo.name}",
                recorded_facts=facts,
                candidates=candidates,
                narrative=narrative,
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            items = ready_doc["sections"][3]["items"]
            self.assertEqual([it["kind"] for it in items], ["final", "prototype"])
            self.assertEqual(validate_final_report(ready_doc, expected_facts=facts, candidates=candidates), [])

            # Legacy report omitting `kind` remains valid (and defaults to `final`).
            legacy_doc = copy.deepcopy(ready_doc)
            legacy_doc["sections"][3]["items"] = [copy.deepcopy(items[0])]
            del legacy_doc["sections"][3]["items"][0]["kind"]
            self.assertEqual(validate_screenshot_entry(legacy_doc["sections"][3]["items"][0]), [])
            self.assertEqual(validate_final_report(legacy_doc, expected_facts=facts, candidates=candidates), [])

            # Invalid kind values are rejected.
            for bad_kind in ("invalid", "", None, 123):
                bad_entry = {**items[0], "kind": bad_kind}
                errs = validate_screenshot_entry(bad_entry)
                self.assertTrue(any(".kind" in e for e in errs), (bad_kind, errs))

            # Candidate agreement enforces kind: flipping final <-> prototype is rejected.
            flipped_doc = copy.deepcopy(ready_doc)
            flipped_doc["sections"][3]["items"][1]["kind"] = "final"
            errs = validate_final_report(flipped_doc, expected_facts=facts, candidates=candidates)
            self.assertTrue(any("kind" in e.lower() for e in errs), errs)

            # Omitting kind on a prototype candidate also violates candidate agreement.
            omitted_proto_doc = copy.deepcopy(ready_doc)
            del omitted_proto_doc["sections"][3]["items"][1]["kind"]
            errs = validate_final_report(omitted_proto_doc, expected_facts=facts, candidates=candidates)
            self.assertTrue(any("kind" in e.lower() for e in errs), errs)

            # SQLite candidate persistence preserves kind across save/list (with and without data).
            run_cli(
                ["task", "start", "kind-check", "--goal", "Check screenshot kind", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref = store.resolve_task_ref(repo, task_id="kind-check")
            db.save_final_report_candidates(tref.pk, candidates)
            loaded_full = db.list_final_report_candidates(tref.pk, include_data=True)
            self.assertEqual([(c["id"], c["kind"]) for c in loaded_full], [("shot-1", "final"), ("proto-1", "prototype")])
            loaded_meta = db.list_final_report_candidates(tref.pk, include_data=False)
            self.assertEqual([(c["id"], c["kind"]) for c in loaded_meta], [("shot-1", "final"), ("proto-1", "prototype")])

            # Additive migration: legacy DB table without `kind` column migrates cleanly with DEFAULT 'final'.
            legacy_db = tmp / "legacy.db"
            conn = sqlite3.connect(str(legacy_db))
            conn.row_factory = sqlite3.Row
            conn.executescript(
                f"""
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO schema_meta(key, value) VALUES ('schema_version', '{SCHEMA_VERSION}');
                CREATE TABLE factories (name TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
                CREATE TABLE projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    factory_name TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    checkout_path TEXT NOT NULL UNIQUE,
                    remote_url TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE tasks (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    task_dir TEXT NOT NULL UNIQUE,
                    worktree_path TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    bug INTEGER NOT NULL DEFAULT 0,
                    port INTEGER,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE task_final_report_candidates (
                    task_pk INTEGER NOT NULL,
                    candidate_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source_case TEXT,
                    unavailable_reason TEXT,
                    mime_type TEXT,
                    size_bytes INTEGER,
                    sha256 TEXT,
                    data_blob BLOB,
                    PRIMARY KEY (task_pk, candidate_id)
                );
                INSERT INTO factories VALUES ('f', '/tmp/f', '2026-01-01T00:00:00Z');
                INSERT INTO projects VALUES (1, 'f', 'p', '/tmp/p', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO tasks VALUES (1, 1, 't1', 't1', '/tmp/t1', '/tmp/w1', 'b', 'abc', 'active', 'build', 'g', 0, NULL, '{{}}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO task_final_report_candidates VALUES (1, 'shot-1', 0, 'legacy.png', 'unavailable', NULL, 'missing', NULL, NULL, NULL, NULL);
                """
            )
            conn.commit()
            state_conn.ensure_schema(conn)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_final_report_candidates)").fetchall()}
            self.assertIn("kind", cols)
            row = conn.execute(
                "SELECT kind FROM task_final_report_candidates WHERE task_pk = 1 AND candidate_id = 'shot-1'"
            ).fetchone()
            self.assertEqual(row["kind"], "final")
            conn.close()

    def test_integration_dual_sha_and_replay_metadata(self) -> None:
        from runweld.workflow.final_report import _build_integration_facts
        from runweld.workflow.report import render_task_report

        with tempfile.TemporaryDirectory(prefix="rw-fr-replay-") as td:
            tmp = Path(td).resolve()
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            init_factory(tmp, "work", state_dir=sdir)
            onboard_repo(repo, factory_name="work", state_dir=sdir)

            # 1. Offline schema advertises optional accepted_head & replayed on both integration views
            schema = json.loads(
                run_cli(["finish", "report", "schema", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout
            )
            integ_fields = schema["sections"]["integration"]["fields"]
            self.assertEqual(integ_fields["accepted_head"]["type"], "string")
            self.assertEqual(integ_fields["accepted_head"]["format"], "git-sha")
            self.assertTrue(integ_fields["accepted_head"]["nullable"])
            self.assertFalse(integ_fields["accepted_head"]["required"])
            self.assertEqual(integ_fields["replayed"]["type"], "boolean")
            self.assertFalse(integ_fields["replayed"]["required"])
            rf_integ = schema["top_level_fields"]["recorded_facts"]["properties"]["integration"]["properties"]
            self.assertEqual(rf_integ["accepted_head"], integ_fields["accepted_head"])
            self.assertEqual(rf_integ["replayed"], integ_fields["replayed"])

            accepted_sha = "1111111222222233333334444444555555566666"
            replayed_sha = "abcdef1234567890abcdef1234567890abcdef12"

            # 2. Legacy reports omitting both accepted_head and replayed remain valid
            legacy_facts = sample_recorded_facts(merge_sha=replayed_sha)
            self.assertNotIn("accepted_head", legacy_facts["integration"])
            self.assertNotIn("replayed", legacy_facts["integration"])
            legacy_ready = assemble_final_report(
                task_id="rep-legacy",
                project=f"work/{repo.name}",
                recorded_facts=legacy_facts,
                candidates=[],
                narrative=sample_narrative([]),
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            self.assertEqual(validate_final_report(legacy_ready, expected_facts=legacy_facts), [])
            legacy_pending = assemble_final_report(
                task_id="rep-legacy",
                project=f"work/{repo.name}",
                recorded_facts=legacy_facts,
                candidates=[],
                narrative=None,
                status="pending",
                revision=1,
            )
            self.assertEqual(validate_final_report(legacy_pending, expected_facts=legacy_facts), [])

            # 3. Newly merged direct (replayed=False, identical SHAs) and replayed (replayed=True, distinct SHAs)
            for label, acc_sha, m_sha, rep_flag in [
                ("direct-ff", accepted_sha, accepted_sha, False),
                ("replayed-ff", accepted_sha, replayed_sha, True),
            ]:
                facts = sample_recorded_facts(merge_sha=m_sha)
                facts["integration"]["accepted_head"] = acc_sha
                facts["integration"]["replayed"] = rep_flag

                ready_doc = assemble_final_report(
                    task_id=f"rep-{label}",
                    project=f"work/{repo.name}",
                    recorded_facts=facts,
                    candidates=[],
                    narrative=sample_narrative([]),
                    status="ready",
                    revision=1,
                    mode="agent",
                    generated_at="2026-12-16T10:05:00Z",
                )
                self.assertEqual(ready_doc["sections"][7]["accepted_head"], acc_sha)
                self.assertEqual(ready_doc["sections"][7]["merge_sha"], m_sha)
                self.assertIs(ready_doc["sections"][7]["replayed"], rep_flag)
                self.assertEqual(validate_final_report(ready_doc, expected_facts=facts), [])

                pending_doc = assemble_final_report(
                    task_id=f"rep-{label}",
                    project=f"work/{repo.name}",
                    recorded_facts=facts,
                    candidates=[],
                    narrative=None,
                    status="pending",
                    revision=1,
                )
                self.assertEqual(pending_doc["recorded_facts"]["integration"]["accepted_head"], acc_sha)
                self.assertIs(pending_doc["recorded_facts"]["integration"]["replayed"], rep_flag)
                self.assertEqual(validate_final_report(pending_doc, expected_facts=facts), [])

                # Tampering accepted_head or replayed against expected_facts is caught
                tampered = copy.deepcopy(ready_doc)
                tampered["sections"][7]["replayed"] = not rep_flag
                if not rep_flag:
                    tampered["sections"][7]["accepted_head"] = acc_sha
                errs = validate_final_report(tampered, expected_facts=facts)
                self.assertTrue(any("integration" in e.lower() for e in errs), (label, errs))

            # 4. Invalid accepted_head / replayed rejections in both ready (sections[7]) and pending (recorded_facts)
            replayed_facts = sample_recorded_facts(merge_sha=replayed_sha)
            replayed_facts["integration"]["accepted_head"] = accepted_sha
            replayed_facts["integration"]["replayed"] = True
            valid_ready = assemble_final_report(
                task_id="rep-invalid",
                project=f"work/{repo.name}",
                recorded_facts=replayed_facts,
                candidates=[],
                narrative=sample_narrative([]),
                status="ready",
                revision=1,
                mode="agent",
                generated_at="2026-12-16T10:05:00Z",
            )
            valid_pending = assemble_final_report(
                task_id="rep-invalid",
                project=f"work/{repo.name}",
                recorded_facts=replayed_facts,
                candidates=[],
                narrative=None,
                status="pending",
                revision=1,
            )

            cancelled_facts = sample_recorded_facts(
                outcome="cancelled",
                mode=None,
                target=None,
                merge_sha=None,
                merge_sha_known=False,
                cleanup_status="not_applicable",
                by="Oleg",
                reason="No longer needed",
            )
            valid_cancelled = assemble_final_report(
                task_id="rep-cancelled",
                project=f"work/{repo.name}",
                recorded_facts=cancelled_facts,
                candidates=[],
                narrative=sample_narrative([]),
                status="ready",
                revision=1,
                mode="deterministic",
                generated_at="2026-12-16T10:05:00Z",
            )

            for label, base_doc, get_integ, mutate, expected_substr in [
                (
                    "ready-bad-accepted-sha",
                    valid_ready,
                    lambda d: d["sections"][7],
                    lambda i: i.__setitem__("accepted_head", "not-a-sha"),
                    "accepted_head",
                ),
                (
                    "pending-bad-accepted-type",
                    valid_pending,
                    lambda d: d["recorded_facts"]["integration"],
                    lambda i: i.__setitem__("accepted_head", 12345),
                    "accepted_head",
                ),
                (
                    "ready-bad-replayed-type",
                    valid_ready,
                    lambda d: d["sections"][7],
                    lambda i: i.__setitem__("replayed", "true"),
                    "replayed",
                ),
                (
                    "pending-bad-replayed-null",
                    valid_pending,
                    lambda d: d["recorded_facts"]["integration"],
                    lambda i: i.__setitem__("replayed", None),
                    "replayed",
                ),
                (
                    "ready-replayed-without-accepted-head-null",
                    valid_ready,
                    lambda d: d["sections"][7],
                    lambda i: i.__setitem__("accepted_head", None),
                    "accepted_head",
                ),
                (
                    "pending-replayed-without-accepted-head-omitted",
                    valid_pending,
                    lambda d: d["recorded_facts"]["integration"],
                    lambda i: i.pop("accepted_head"),
                    "accepted_head",
                ),
                (
                    "cancelled-with-replayed-true",
                    valid_cancelled,
                    lambda d: d["sections"][7],
                    lambda i: i.update({"accepted_head": accepted_sha, "replayed": True}),
                    "replayed",
                ),
            ]:
                bad_doc = copy.deepcopy(base_doc)
                mutate(get_integ(bad_doc))
                errs = validate_final_report(bad_doc)
                self.assertTrue(
                    any(expected_substr in e.lower() for e in errs),
                    f"{label}: expected {expected_substr!r} in {errs!r}",
                )

            # 5. _build_integration_facts emits accepted_head & replayed on merged tasks, leaves non-merged unchanged
            merged_replayed_state = {
                "status": "merged",
                "stage": "finish",
                "branch": "runweld/replay-task",
                "run": {"finish": {"how": "ff-only", "target": "main"}},
                "human_gate": {"acceptance": {"by": "Oleg", "head": accepted_sha}},
                "finish": {
                    "merged_at": "2026-12-16T10:00:00Z",
                    "merged_commit": replayed_sha,
                    "accepted_head": accepted_sha,
                    "replayed": True,
                    "cleanup_pending": [],
                },
            }
            integ_replayed = _build_integration_facts(merged_replayed_state, forbidden_roots=[])
            self.assertEqual(integ_replayed["accepted_head"], accepted_sha)
            self.assertEqual(integ_replayed["merge_sha"], replayed_sha)
            self.assertIs(integ_replayed["replayed"], True)

            # Fallback to human_gate.acceptance.head and default replayed=False when finish fields omitted
            merged_fallback_state = {
                "status": "merged",
                "stage": "finish",
                "branch": "runweld/direct-task",
                "run": {"finish": {"how": "ff-only", "target": "main"}},
                "human_gate": {"acceptance": {"by": "Oleg", "head": accepted_sha}},
                "finish": {
                    "merged_at": "2026-12-16T10:00:00Z",
                    "merged_commit": accepted_sha,
                    "cleanup_pending": [],
                },
            }
            integ_fallback = _build_integration_facts(merged_fallback_state, forbidden_roots=[])
            self.assertEqual(integ_fallback["accepted_head"], accepted_sha)
            self.assertEqual(integ_fallback["merge_sha"], accepted_sha)
            self.assertIs(integ_fallback["replayed"], False)

            # Non-merged (cancelled) task omits accepted_head and replayed
            cancelled_state = {
                "status": "cancelled",
                "stage": "build",
                "branch": "runweld/cancel-task",
                "outcome": {"at": "2026-12-16T10:00:00Z", "stage": "build", "by": "Oleg", "reason": "Stop"},
                "finish": {},
            }
            integ_cancelled = _build_integration_facts(cancelled_state, forbidden_roots=[])
            self.assertNotIn("accepted_head", integ_cancelled)
            self.assertNotIn("replayed", integ_cancelled)

            # 6. render_task_report includes Accepted HEAD, Merged HEAD, and Replayed on finished tasks
            run_cli(
                ["task", "start", "report-meta", "--goal", "Verify report.md metadata", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            )
            tref = store.resolve_task_ref(repo, task_id="report-meta")
            base_state = store.load_state(tref)

            # Active unfinished task omits finish SHA/replay metadata
            active_md = render_task_report(tref, base_state, attempts=[], events=[])
            self.assertNotIn("Accepted HEAD", active_md)
            self.assertNotIn("Merged HEAD", active_md)
            self.assertNotIn("Replayed", active_md)

            # Replayed merged task renders distinct Accepted HEAD, Merged HEAD, and Replayed: true
            replayed_st = copy.deepcopy(base_state)
            replayed_st["status"] = "merged"
            replayed_st["stage"] = "finish"
            replayed_st["human_gate"]["acceptance"] = {"by": "Oleg", "head": accepted_sha}
            replayed_st["finish"]["accepted_head"] = accepted_sha
            replayed_st["finish"]["merged_commit"] = replayed_sha
            replayed_st["finish"]["replayed"] = True
            replayed_md = render_task_report(tref, replayed_st, attempts=[], events=[])
            self.assertIn(f"- **Accepted HEAD:** `{accepted_sha}`", replayed_md)
            self.assertIn(f"- **Merged HEAD:** `{replayed_sha}`", replayed_md)
            self.assertIn("- **Replayed:** `true`", replayed_md)

            # Direct merged task renders identical Accepted HEAD and Merged HEAD, and Replayed: false
            direct_st = copy.deepcopy(base_state)
            direct_st["status"] = "merged"
            direct_st["stage"] = "finish"
            direct_st["human_gate"]["acceptance"] = {"by": "Oleg", "head": accepted_sha}
            direct_st["finish"]["accepted_head"] = accepted_sha
            direct_st["finish"]["merged_commit"] = accepted_sha
            direct_st["finish"]["replayed"] = False
            direct_md = render_task_report(tref, direct_st, attempts=[], events=[])
            self.assertIn(f"- **Accepted HEAD:** `{accepted_sha}`", direct_md)
            self.assertIn(f"- **Merged HEAD:** `{accepted_sha}`", direct_md)
            self.assertIn("- **Replayed:** `false`", direct_md)

            # Legacy merged task without finish.accepted_head or finish.replayed falls back cleanly
            legacy_st = copy.deepcopy(base_state)
            legacy_st["status"] = "merged"
            legacy_st["stage"] = "finish"
            legacy_st["human_gate"]["acceptance"] = {"by": "Oleg", "head": accepted_sha}
            legacy_st["finish"]["merged_commit"] = accepted_sha
            legacy_md = render_task_report(tref, legacy_st, attempts=[], events=[])
            self.assertIn(f"- **Accepted HEAD:** `{accepted_sha}`", legacy_md)
            self.assertIn(f"- **Merged HEAD:** `{accepted_sha}`", legacy_md)
            self.assertIn("- **Replayed:** `false`", legacy_md)


if __name__ == "__main__":
    unittest.main()
