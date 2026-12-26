"""Phase 1: Inbox v1 contract, policy validation, secret isolation, and config persistence."""

from __future__ import annotations

import base64
import copy
import hashlib
import os
from pathlib import Path
import stat
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from runweld.core.final_report import assemble_final_report, validate_final_report
from runweld.core.inbox import (
    INBOX_ALLOWED_FIELDS,
    INBOX_ATTACHMENT_MODES,
    INBOX_CONTRACT_VERSION,
    INBOX_DEFAULT_FIELDS,
    INBOX_NOTIFY_HINTS,
    build_final_report_envelope,
    build_letter_id,
    build_session_payload,
    clear_host_inbox_config,
    compute_final_report_notify,
    compute_session_notify,
    encode_letter_id_segment,
    inbox_contract_schema,
    is_host_inbox_enabled,
    is_inbox_enabled_for_paths,
    read_host_inbox_config,
    redact_inbox_secret,
    validate_factory_inbox_policy,
    validate_final_report_envelope,
    validate_host_id,
    validate_inbox_url,
    validate_project_inbox_override,
    validate_session_payload,
    write_host_inbox_config,
)
from runweld.core.models import FactoryRef, ProjectRef, host_inbox_path
from runweld.engine.inbox import _build_session_progress
from runweld.errors import RunweldError
from runweld.factory.config import (
    clear_factory_inbox_secret,
    parse_factory_inbox,
    parse_project_inbox,
    read_factory_config,
    read_factory_inbox_secret,
    read_project_file,
    resolve_effective_inbox_policy,
    write_factory_config,
    write_factory_inbox_secret,
    write_project_file,
)


def make_png(width: int = 1, height: int = 1) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" + b"\x00\xff\x00" * width
    idat = zlib.compress(raw * height)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def make_ready_report(*, generated_at: str = "2026-12-18T10:00:00Z", revision: int = 1) -> dict:
    png = make_png()
    cand = {
        "id": "shot-1",
        "name": "home.png",
        "status": "available",
        "source_case": "Done 1",
        "unavailable_reason": None,
        "mime_type": "image/png",
        "size_bytes": len(png),
        "sha256": hashlib.sha256(png).hexdigest(),
        "data_base64": base64.b64encode(png).decode("ascii"),
    }
    facts = {
        "goal": "Ship inbox publisher",
        "phases": [
            {
                "id": 1,
                "title": "Contract",
                "status": "done",
                "summary": "Added contract",
                "commits": ["1111111222222233333334444444555555566666"],
            }
        ],
        "commits": [
            {
                "sha": "1111111222222233333334444444555555566666",
                "subject": "feat: inbox contract",
                "phase_id": 1,
            }
        ],
        "decisions": [],
        "rounds": [],
        "commands": [
            {
                "command": "scripts/check",
                "in_full": True,
                "in_required": True,
                "status": "passed",
                "exit_code": 0,
                "detail": None,
            }
        ],
        "done_cases": [
            {
                "id": "Done 1",
                "label": "Schema renders offline",
                "status": "passed",
                "detail": "Verified",
                "attachment_unavailable": False,
                "attachment_note": None,
            }
        ],
        "limitations": [],
        "integration": {
            "outcome": "merged",
            "at": "2026-12-18T09:59:00Z",
            "stage": "finish",
            "mode": "ff-only",
            "target": "main",
            "branch": "runweld/inbox-publish",
            "merge_sha": "abcdef1234567890abcdef1234567890abcdef12",
            "merge_sha_known": True,
            "request_url": None,
            "cleanup_status": "completed",
            "cleanup_pending": [],
            "by": None,
            "reason": None,
        },
        "stats": {
            "elapsed_seconds": 42.0,
            "agent_seconds": 15.0,
            "tokens": {"input": 100, "cached": 10, "output": 50, "total": 160},
            "counts": {"phases": 1, "cycles": 1, "rounds": 0, "attempts": 1},
            "models": ["agy/gemini-4-neon"],
        },
    }
    narrative = {
        "summary": "Implemented the Inbox v1 contract and verified it.",
        "scope_note": None,
        "changes_narrative": "Added Layer-0 contract and config validation.",
        "screenshots": [{"id": "shot-1", "caption": "Home screen"}],
        "screenshots_note": None,
        "decisions_and_rounds_narrative": "No follow-up rounds required.",
        "limitations_summary": "None.",
        "caveats": [],
    }
    return assemble_final_report(
        task_id="inbox-publish",
        project="personal/runweld",
        recorded_facts=facts,
        candidates=[cand],
        narrative=narrative,
        status="ready",
        revision=revision,
        mode="agent",
        generated_at=generated_at,
    )


def assert_raises_runweld(fn, expected_code: str | None = None) -> RunweldError:
    try:
        fn()
    except RunweldError as exc:
        if expected_code is not None:
            assert exc.code == expected_code, f"expected {expected_code!r}, got {exc.code!r}: {exc.message}"
        return exc
    raise AssertionError(f"expected RunweldError ({expected_code!r}) but call succeeded")


class InboxContractTests(unittest.TestCase):
    def test_inbox_contract_validation_and_persistence(self) -> None:
        # 1. Offline contract schema
        schema = inbox_contract_schema()
        assert schema["contract_version"] == INBOX_CONTRACT_VERSION == 1
        assert schema["endpoints"]["session"]["method"] == "PUT"
        assert schema["endpoints"]["session"]["path"] == "/v1/ingest/tasks/<encoded_letter_id>/session"
        assert schema["endpoints"]["final_report"]["method"] == "PUT"
        assert schema["endpoints"]["final_report"]["path"] == "/v1/ingest/tasks/<encoded_letter_id>/final-report"
        assert schema["endpoints"]["ping"]["method"] == "GET"
        assert schema["endpoints"]["ping"]["path"] == "/v1/ingest/ping"
        assert schema["allowed_fields"] == list(INBOX_ALLOWED_FIELDS)
        assert schema["default_fields"] == list(INBOX_DEFAULT_FIELDS)
        assert schema["attachments_modes"] == list(INBOX_ATTACHMENT_MODES)
        assert schema["notify_hints"] == list(INBOX_NOTIFY_HINTS)
        assert schema["forbidden_data"]["forbids_local_paths"] is True
        assert schema["forbidden_data"]["forbids_secrets"] is True
        assert schema["transport"]["redirects"] == "disabled"

        # 2. URL validation
        assert validate_inbox_url("https://inbox.example.com/") == "https://inbox.example.com"
        assert validate_inbox_url("https://inbox.example.com/api/v1/") == "https://inbox.example.com/api/v1"
        assert validate_inbox_url("http://127.0.0.1:8787/") == "http://127.0.0.1:8787"
        assert validate_inbox_url("http://localhost:8787") == "http://localhost:8787"
        assert validate_inbox_url("http://[::1]:8787/") == "http://[::1]:8787"

        assert_raises_runweld(lambda: validate_inbox_url("http://inbox.example.com"), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url("http://192.168.1.10:8080"), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url("https://user:pass@inbox.example.com"), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url("https://inbox.example.com?foo=bar"), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url("https://inbox.example.com#frag"), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url("ftp://inbox.example.com"), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url(""), "bad-inbox-url")
        assert_raises_runweld(lambda: validate_inbox_url("https://inbox.example.com\n"), "bad-inbox-url")

        # 3. Policy & secret key validation
        default_pol = validate_factory_inbox_policy(None)
        assert default_pol["enabled"] is False
        assert default_pol["url"] is None
        assert default_pol["recipient"] is None
        assert default_pol["fields"] == list(INBOX_DEFAULT_FIELDS)
        assert default_pol["attachments"] == "inline"

        enabled_pol = validate_factory_inbox_policy(
            {
                "enabled": True,
                "url": "https://inbox.example.com/",
                "recipient": "oleg",
                "fields": ["goal", "summary", "goal"],
                "attachments": "none",
            }
        )
        assert enabled_pol["enabled"] is True
        assert enabled_pol["url"] == "https://inbox.example.com"
        assert enabled_pol["recipient"] == "oleg"
        assert enabled_pol["fields"] == ["goal", "summary"]
        assert enabled_pol["attachments"] == "none"

        assert_raises_runweld(
            lambda: validate_factory_inbox_policy({"enabled": True, "recipient": "oleg"}),
            "bad-inbox-config",
        )
        assert_raises_runweld(
            lambda: validate_factory_inbox_policy({"enabled": True, "url": "https://inbox.example.com"}),
            "bad-inbox-config",
        )
        assert_raises_runweld(
            lambda: validate_factory_inbox_policy({"enabled": False, "fields": ["unknown_field"]}),
            "bad-inbox-config",
        )
        assert_raises_runweld(
            lambda: validate_factory_inbox_policy({"enabled": False, "attachments": "link"}),
            "bad-inbox-config",
        )
        for secret_key in ("token", "bearer_token", "secret", "api_key", "password", "authorization", "Bearer_Token"):
            assert_raises_runweld(
                lambda k=secret_key: validate_factory_inbox_policy({"enabled": False, k: "super-secret"}),
                "forbidden-inbox-secret",
            )
            assert_raises_runweld(
                lambda k=secret_key: validate_project_inbox_override({k: "super-secret"}),
                "forbidden-inbox-secret",
            )

        assert validate_project_inbox_override(None) == {}
        assert validate_project_inbox_override({"enabled": False}) == {"enabled": False}
        assert_raises_runweld(
            lambda: validate_project_inbox_override({"url": "https://inbox.example.com"}),
            "bad-inbox-config",
        )

        # 4. letter_id and RFC 3986 percent-encoding
        lid = build_letter_id("personal", "runweld", "2026-12-18-inbox-publish")
        assert lid == "personal/runweld:2026-12-18-inbox-publish"
        encoded = encode_letter_id_segment(lid)
        assert encoded == "personal%2Frunweld%3A2026-12-18-inbox-publish"
        assert "/" not in encoded and ":" not in encoded

        # 5. Deterministic notify_hint and idempotent notify_key
        hint1, key1 = compute_session_notify(
            letter_id=lid,
            display_state="waiting",
            stage="clarify",
            checkpoint="clarify_questions",
            questions=["Which port?"],
        )
        _hint2, key2 = compute_session_notify(
            letter_id=lid,
            display_state="waiting",
            stage="clarify",
            checkpoint="clarify_questions",
            questions=["Which port?"],
        )
        assert hint1 == "waiting_human" and key1 == key2
        _, key_new_q = compute_session_notify(
            letter_id=lid,
            display_state="waiting",
            stage="clarify",
            checkpoint="clarify_questions",
            questions=["Which port?", "Which host?"],
        )
        assert key_new_q != key1

        h_block, _ = compute_session_notify(
            letter_id=lid, display_state="blocked", stage="build", outcome="failed", reason="test failed"
        )
        assert h_block == "blocked"
        h_done, _ = compute_session_notify(
            letter_id=lid, display_state="completed", stage="finish", status="merged", outcome="merged"
        )
        assert h_done == "completed"
        h_cancel, _ = compute_session_notify(
            letter_id=lid, display_state="cancelled", stage="build", status="cancelled"
        )
        assert h_cancel == "cancelled"
        h_run, _ = compute_session_notify(letter_id=lid, display_state="running", stage="build")
        assert h_run == "none"

        fr_hint1, fr_key1 = compute_final_report_notify(letter_id=lid, generated_at="2026-12-18T10:00:00Z")
        _, fr_key2 = compute_final_report_notify(letter_id=lid, generated_at="2026-12-18T10:00:00Z")
        _, fr_key3 = compute_final_report_notify(letter_id=lid, generated_at="2026-12-18T10:05:00Z")
        assert fr_hint1 == "final_report_ready"
        assert fr_key1 == fr_key2
        assert fr_key3 != fr_key1

        # 6. Secret redaction
        redacted = redact_inbox_secret(
            "HTTP 401 with Authorization: Bearer top-secret-xyz and raw top-secret-xyz",
            "top-secret-xyz",
        )
        assert "top-secret-xyz" not in redacted
        assert "Bearer [redacted]" in redacted

        # 7. Session payload builder & validator
        secret_val = "rwi_live_secret_token_98765"
        payload = build_session_payload(
            factory="personal",
            project="personal/runweld",
            task_id="inbox-publish",
            folder="2026-12-18-inbox-publish",
            recipient="oleg",
            seq=3,
            sent_at="2026-12-18T10:01:00Z",
            status="active",
            stage="build",
            display_state="blocked",
            updated_at="2026-12-18T10:00:30Z",
            created_at="2026-12-18T09:00:00Z",
            last_activity_at="2026-12-18T10:00:25Z",
            final_report_status=None,
            final_report_revision=None,
            selected_fields=["goal", "reason", "questions"],
            goal="Fix /Users/alice/dev/app/src/main.py with token rwi_live_secret_token_98765",
            reason="build failed: see /tmp/runweld/run.log and ~/secret.txt",
            questions=["Check /Users/alice/dev/app/README.md?"],
            summary="Should be omitted because summary is not in selected_fields",
            forbidden_roots=["/Users/alice/dev/app"],
            secrets=[secret_val],
        )
        assert payload["contract_version"] == 1
        assert payload["kind"] == "session"
        assert payload["letter_id"] == lid
        assert "summary" not in payload
        assert "progress" not in payload
        assert "/Users/alice" not in payload["goal"]
        assert secret_val not in payload["goal"]
        assert "/tmp/" not in payload["reason"]
        assert "~/" not in payload["reason"]
        assert (
            validate_session_payload(
                payload,
                allowed_fields=["goal", "reason", "questions"],
                forbidden_roots=["/Users/alice/dev/app"],
                secrets=[secret_val],
            )
            == []
        )

        # Validator catches local paths, forbidden keys, and leaked secrets
        bad_path_payload = copy.deepcopy(payload)
        bad_path_payload["goal"] = "See /Users/bob/private/file.txt"
        assert validate_session_payload(bad_path_payload), "expected local path rejection"

        bad_key_payload = copy.deepcopy(payload)
        bad_key_payload["progress"] = {"pid": 12345}
        assert validate_session_payload(bad_key_payload), "expected forbidden pid key rejection"

        bad_secret_payload = copy.deepcopy(payload)
        bad_secret_payload["goal"] = f"leaked {secret_val}"
        assert validate_session_payload(bad_secret_payload, secrets=[secret_val]), "expected secret rejection"

        # Keep the legacy summary and field selection when dependencies are unavailable.
        session_args = {
            field: payload[field]
            for field in (
                "factory",
                "project",
                "task_id",
                "folder",
                "recipient",
                "seq",
                "status",
                "stage",
                "display_state",
                "created_at",
                "sent_at",
            )
        }
        legacy_state = {
            "plan": {"phases": [{"n": 1, "title": "Start", "status": "done"}, {"n": 2, "title": "Next"}]},
            "review": {"cycles": [{}, {}]},
            "rounds": [{}],
        }
        attempts = [{"role": "implementer"}, {"role": "reviewer"}, {"role": "reporter"}]
        legacy_progress = _build_session_progress(legacy_state, attempts)
        assert legacy_progress == {
            "phases_total": 2,
            "phases_done": 1,
            "current_phase": {"n": 2, "title": "Next", "status": "waiting"},
            "review_cycles": 2,
            "rounds": 1,
            "round_items": [],
            "attempts": 2,
        }
        assert build_session_payload(**session_args, progress=legacy_progress)["progress"] == legacy_progress
        assert "progress" not in build_session_payload(
            **session_args, progress=legacy_progress, selected_fields=["goal"]
        )

        # Sparse IDs, forward references and the original order of direct prerequisites survive projection.
        plan_phases = [
            {
                "n": 20,
                "title": f"First /Users/alice/dev/app/file.py with {secret_val}",
                "status": "waiting",
                "waits": [10],
                "territory": ["file.py"],
                "grants": ["other.py"],
                "report": {"commits": ["internal"]},
            },
            {"n": 30, "title": "Second", "status": "in progress", "waits": [10]},
            {"n": 10, "title": "Root", "status": "done", "waits": []},
            {"n": 40, "title": "Join", "status": "waiting", "waits": [30, 20]},
        ]
        progress = _build_session_progress({"plan": {"phases": plan_phases}}, [])
        snapshot = build_session_payload(
            **session_args, progress=progress, forbidden_roots=["/Users/alice/dev/app"], secrets=[secret_val]
        )
        assert snapshot["progress"]["phases"] == [
            {"id": 20, "title": "First file.py with [redacted]", "status": "waiting", "waits": [10], "summary": None, "commits": []},
            {"id": 30, "title": "Second", "status": "in progress", "waits": [10], "summary": None, "commits": []},
            {"id": 10, "title": "Root", "status": "done", "waits": [], "summary": None, "commits": []},
            {"id": 40, "title": "Join", "status": "waiting", "waits": [30, 20], "summary": None, "commits": []},
        ]
        assert snapshot["progress"]["phases_total"] == 4
        assert snapshot["progress"]["phases_done"] == 1
        assert snapshot["progress"]["current_phase"] == {
            "n": 20,
            "title": "First file.py with [redacted]",
            "status": "waiting",
        }
        assert "progress" not in build_session_payload(**session_args, progress=progress, selected_fields=["goal"])

        done_progress = _build_session_progress(
            {"plan": {"phases": [dict(phase, status="done") for phase in plan_phases]}}, []
        )
        done_snapshot = build_session_payload(**session_args, progress=done_progress, secrets=[secret_val])
        assert done_snapshot["progress"]["phases_done"] == 4
        assert done_snapshot["progress"]["current_phase"] is None
        del done_snapshot["progress"]["current_phase"]
        assert any("progress.current_phase" in error for error in validate_session_payload(done_snapshot))

        invalid_phases = [
            ([], "phases"),
            (None, "phases"),
            (17, "phases"),
            ([None, *plan_phases[1:]], "phases[0]"),
            ([{k: v for k, v in plan_phases[0].items() if k != "waits"}, *plan_phases[1:]], "phases[0].waits"),
            ([dict(plan_phases[0], n=30), *plan_phases[1:]], "phases[1].id"),
            ([dict(plan_phases[0], waits=[40]), *plan_phases[1:]], "phases"),
        ]
        for changes, field in [
            ({"n": 0}, "id"),
            ({"n": -1}, "id"),
            ({"n": True}, "id"),
            ({"n": 20.0}, "id"),
            ({"n": "bad"}, "id"),
            ({"n": {}}, "id"),
            ({"waits": None}, "waits"),
            ({"waits": "10"}, "waits"),
            ({"waits": [True]}, "waits"),
            ({"waits": [10.0]}, "waits"),
            ({"waits": [10, 10]}, "waits"),
            ({"waits": [20]}, "waits"),
            ({"waits": [99]}, "waits"),
        ]:
            invalid_phases.append(([dict(plan_phases[0], **changes), *plan_phases[1:]], f"phases[0].{field}"))

        for rows, path in invalid_phases:
            fallback = _build_session_progress({"plan": {"phases": rows}}, [])
            assert "phases" not in fallback, rows
            legacy_snapshot = build_session_payload(**session_args, progress=fallback, secrets=[secret_val])
            assert "phases" not in legacy_snapshot["progress"]

            bad_snapshot = copy.deepcopy(snapshot)
            bad_snapshot["progress"]["phases"] = (
                [
                    {"id": row["n"], **{k: row[k] for k in ("title", "status", "waits") if k in row}}
                    if isinstance(row, dict)
                    else row
                    for row in rows
                ]
                if isinstance(rows, list)
                else rows
            )
            errors = validate_session_payload(bad_snapshot)
            assert any(f"progress.{path}" in error for error in errors), (path, errors)

        for raw_id, expected in [("bad", 0), ({}, 0), ("20", 20)]:
            fallback = _build_session_progress({"plan": {"phases": [dict(plan_phases[0], n=raw_id)]}}, [])
            assert fallback["current_phase"]["n"] == expected

        assert_raises_runweld(
            lambda: build_session_payload(**session_args, progress={**legacy_progress, "phases": None}),
            "invalid-inbox-payload",
        )

        for field, value in [
            ("phases_total", 5),
            ("phases_done", 2),
            ("phases_done", True),
            ("current_phase", None),
            ("current_phase", {"n": 20.0, "title": "First file.py with [redacted]", "status": "waiting"}),
            ("current_phase", {"n": 20, "title": "Wrong title", "status": "waiting"}),
            ("current_phase", {"n": 20, "title": "First file.py with [redacted]", "status": "in progress"}),
            ("current_phase", {"n": 30, "title": "Second", "status": "in progress"}),
        ]:
            bad_snapshot = {**snapshot, "progress": {**snapshot["progress"], field: value}}
            assert any(f"progress.{field}" in error for error in validate_session_payload(bad_snapshot)), field

        for changes, field in [({"title": None}, "title"), ({"status": []}, "status"), ({"territory": []}, "territory")]:
            bad_snapshot = copy.deepcopy(snapshot)
            bad_snapshot["progress"]["phases"][0].update(changes)
            assert any(f"progress.phases[0].{field}" in error for error in validate_session_payload(bad_snapshot)), field

        # 8. Final Report envelope: attachments = "inline" vs "none"
        ready_doc = make_ready_report(generated_at="2026-12-18T10:00:00Z", revision=1)
        env_inline = build_final_report_envelope(
            factory="personal",
            project="personal/runweld",
            task_id="inbox-publish",
            folder="2026-12-18-inbox-publish",
            recipient="oleg",
            seq=1,
            sent_at="2026-12-18T10:02:00Z",
            final_report=ready_doc,
            attachments="inline",
        )
        assert validate_final_report_envelope(env_inline) == []
        assert env_inline["final_report"]["sections"][3]["items"][0]["status"] == "available"
        assert env_inline["final_report"]["sections"][3]["items"][0]["data_base64"] is not None

        env_none = build_final_report_envelope(
            factory="personal",
            project="personal/runweld",
            task_id="inbox-publish",
            folder="2026-12-18-inbox-publish",
            recipient="oleg",
            seq=2,
            sent_at="2026-12-18T10:03:00Z",
            final_report=ready_doc,
            attachments="none",
        )
        assert validate_final_report_envelope(env_none) == []
        assert validate_final_report(env_none["final_report"]) == []
        stripped_item = env_none["final_report"]["sections"][3]["items"][0]
        assert stripped_item["status"] == "unavailable"
        assert stripped_item["data_base64"] is None
        assert stripped_item["mime_type"] is None
        assert stripped_item["size_bytes"] is None
        assert stripped_item["sha256"] is None
        assert stripped_item["unavailable_reason"]

        # Cleanup refresh (same generated_at, bumped revision) keeps identical notify_key
        refreshed_doc = make_ready_report(generated_at="2026-12-18T10:00:00Z", revision=2)
        env_refresh = build_final_report_envelope(
            factory="personal",
            project="personal/runweld",
            task_id="inbox-publish",
            folder="2026-12-18-inbox-publish",
            recipient="oleg",
            seq=3,
            sent_at="2026-12-18T10:04:00Z",
            final_report=refreshed_doc,
            attachments="inline",
        )
        assert env_refresh["notify_key"] == env_inline["notify_key"]

        # Non-ready report is rejected
        pending_doc = copy.deepcopy(ready_doc)
        pending_doc["status"] = "pending"
        assert_raises_runweld(
            lambda: build_final_report_envelope(
                factory="personal",
                project="personal/runweld",
                task_id="inbox-publish",
                folder="2026-12-18-inbox-publish",
                recipient="oleg",
                seq=1,
                final_report=pending_doc,
            ),
            "invalid-inbox-payload",
        )

        # 9. FactoryRef.local_inbox_path, config persistence, secret isolation, and Layer-0 path check
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            with patch.dict(os.environ, {"RUNWELD_STATE_DIR": str(state_dir)}, clear=False):
                froot = state_dir / "factories" / "personal"
                froot.mkdir(parents=True, exist_ok=True)
                fref = FactoryRef(name="personal", root=froot)
                assert fref.local_inbox_path == (state_dir / "local" / "personal" / "inbox.toml").resolve()

                pref_a = ProjectRef(id=1, factory=fref, slug="app-a", checkout=tmp_path / "app-a")
                pref_b = ProjectRef(id=2, factory=fref, slug="app-b", checkout=tmp_path / "app-b")

                # Default factory (no [inbox]) -> disabled
                write_factory_config(
                    fref,
                    {
                        "name": "personal",
                    },
                )
                write_project_file(pref_a, {"slug": "app-a"})
                write_project_file(pref_b, {"slug": "app-b"})

                assert is_inbox_enabled_for_paths(fref.config_path, pref_a.config_path) is False
                eff_default = resolve_effective_inbox_policy(fref, pref_a)
                assert eff_default["enabled"] is False
                assert eff_default["factory_enabled"] is False

                # Enable factory [inbox] and verify preservation across unrelated config rewrites
                fcfg = read_factory_config(fref, required=True)
                assert fcfg is not None
                fcfg["inbox"] = {
                    "enabled": True,
                    "url": "http://127.0.0.1:9911/",
                    "recipient": "tester",
                    "fields": ["goal", "summary"],
                    "attachments": "none",
                }
                write_factory_config(fref, fcfg)

                # Simulate another config write (e.g., changing retention_days)
                fcfg2 = read_factory_config(fref, required=True)
                assert fcfg2 is not None
                fcfg2["cleanup"] = {"retention_days": 14}
                write_factory_config(fref, fcfg2)

                fcfg3 = read_factory_config(fref, required=True)
                assert fcfg3 is not None
                parsed_inbox = parse_factory_inbox(fcfg3)
                assert parsed_inbox["enabled"] is True
                assert parsed_inbox["url"] == "http://127.0.0.1:9911"
                assert parsed_inbox["recipient"] == "tester"
                assert parsed_inbox["fields"] == ["goal", "summary"]
                assert parsed_inbox["attachments"] == "none"

                assert is_inbox_enabled_for_paths(fref.config_path, pref_a.config_path) is True
                assert is_inbox_enabled_for_paths(fref.config_path, pref_b.config_path) is True

                # Opt out project A and verify preservation across project config rewrites
                pcfg_a = read_project_file(pref_a, required=True)
                assert pcfg_a is not None
                pcfg_a["inbox"] = {"enabled": False}
                write_project_file(pref_a, pcfg_a)

                pcfg_a2 = read_project_file(pref_a, required=True)
                assert pcfg_a2 is not None
                pcfg_a2["remote"] = "https://example.com/org/app-a.git"
                write_project_file(pref_a, pcfg_a2)

                pcfg_a3 = read_project_file(pref_a, required=True)
                assert parse_project_inbox(pcfg_a3) == {"enabled": False}

                assert is_inbox_enabled_for_paths(fref.config_path, pref_a.config_path) is False
                assert is_inbox_enabled_for_paths(fref.config_path, pref_b.config_path) is True

                eff_a = resolve_effective_inbox_policy(fref, pref_a)
                assert eff_a["enabled"] is False and eff_a["project_opted_out"] is True
                eff_b = resolve_effective_inbox_policy(fref, pref_b)
                assert eff_b["enabled"] is True and eff_b["project_opted_out"] is False

                # Token secret storage: strictly 0600, read/clear round-trip
                assert read_factory_inbox_secret(fref) is None
                secret_path = write_factory_inbox_secret(fref, "rwi_test_bearer_token_123")
                assert secret_path == fref.local_inbox_path
                mode = stat.S_IMODE(secret_path.stat().st_mode)
                assert mode == 0o600, f"expected 0600, got {oct(mode)}"
                assert read_factory_inbox_secret(fref) == "rwi_test_bearer_token_123"
                assert "rwi_test_bearer_token_123" not in fref.config_path.read_text(encoding="utf-8")
                assert clear_factory_inbox_secret(fref) is True
                assert clear_factory_inbox_secret(fref) is False
                assert read_factory_inbox_secret(fref) is None

                # Reject secret keys written directly into factory.toml or project.toml
                bad_factory = FactoryRef(name="badfac", root=tmp_path / "badfac")
                bad_factory.root.mkdir(parents=True, exist_ok=True)
                bad_factory.config_path.write_text(
                    'schema_version = 9\nname = "badfac"\n\n[inbox]\nenabled = true\nurl = "https://inbox.example.com"\nrecipient = "me"\nbearer_token = "oops"\n',
                    encoding="utf-8",
                )
                assert_raises_runweld(lambda: read_factory_config(bad_factory, required=True), "forbidden-inbox-secret")
                assert is_inbox_enabled_for_paths(bad_factory.config_path) is False

                bad_proj = ProjectRef(id=3, factory=fref, slug="badproj", checkout=tmp_path / "badproj")
                bad_proj.project_dir.mkdir(parents=True, exist_ok=True)
                bad_proj.config_path.write_text(
                    'schema_version = 9\nslug = "badproj"\n\n[inbox]\ntoken = "oops"\n',
                    encoding="utf-8",
                )
                assert_raises_runweld(lambda: read_project_file(bad_proj, required=True), "forbidden-inbox-secret")
                assert is_inbox_enabled_for_paths(fref.config_path, bad_proj.config_path) is False

                # Reject non-loopback http:// in factory.toml
                bad_http = FactoryRef(name="badhttp", root=tmp_path / "badhttp")
                bad_http.root.mkdir(parents=True, exist_ok=True)
                bad_http.config_path.write_text(
                    'schema_version = 9\nname = "badhttp"\n\n[inbox]\nenabled = true\nurl = "http://inbox.example.com"\nrecipient = "me"\n',
                    encoding="utf-8",
                )
                assert_raises_runweld(lambda: read_factory_config(bad_http, required=True), "bad-inbox-url")

                # 10. Multi-host letter_id, host pairing schema, and host-level default-ON precedence
                assert schema["endpoints"]["host_pair"]["method"] == "POST"
                assert schema["endpoints"]["host_pair"]["path"] == "/v1/hosts/pair"
                assert schema["endpoints"]["host_factories"]["method"] == "PUT"
                assert schema["endpoints"]["host_factories"]["path"] == "/v1/hosts/factories"
                assert schema["endpoints"]["host_disconnect"]["method"] == "POST"
                assert schema["endpoints"]["host_disconnect"]["path"] == "/v1/hosts/disconnect"
                assert schema["letter_id"]["host_scoped_format"] == "<host_id>@<factory>/<project>:<YYYY-MM-DD>-<task_id>"
                assert schema["secret_isolation"]["host_config_path"] == "$RUNWELD_STATE_DIR/local/inbox.toml"

                host_lid = build_letter_id("personal", "runweld", "2026-12-19-inbox-publish", host_id="h_macmini")
                assert host_lid == "h_macmini@personal/runweld:2026-12-19-inbox-publish"
                assert encode_letter_id_segment(host_lid) == "h_macmini%40personal%2Frunweld%3A2026-12-19-inbox-publish"
                assert_raises_runweld(lambda: validate_host_id("Bad Host!"), "bad-host-id")
                assert_raises_runweld(
                    lambda: build_letter_id("personal", "runweld", "2026-12-19-t", host_id="X"), "bad-host-id"
                )

                host_sess = build_session_payload(
                    factory="personal",
                    project="personal/runweld",
                    task_id="inbox-publish",
                    folder="2026-12-19-inbox-publish",
                    recipient="Mac Mini",
                    host_id="h_macmini",
                    seq=1,
                    sent_at="2026-12-19T10:00:00Z",
                    status="active",
                    stage="clarify",
                    display_state="waiting",
                    updated_at="2026-12-19T10:00:00Z",
                    created_at="2026-12-19T09:00:00Z",
                    last_activity_at="2026-12-19T10:00:00Z",
                    questions=["Ship it?"],
                )
                assert host_sess["letter_id"] == host_lid
                assert host_lid in host_sess["notify_key"]
                assert validate_session_payload(host_sess) == []

                host_fr = build_final_report_envelope(
                    factory="personal",
                    project="personal/runweld",
                    task_id="inbox-publish",
                    folder="2026-12-19-inbox-publish",
                    recipient="Mac Mini",
                    host_id="h_macmini",
                    seq=1,
                    sent_at="2026-12-19T10:02:00Z",
                    final_report=ready_doc,
                    attachments="inline",
                )
                assert host_fr["letter_id"] == host_lid
                assert host_lid in host_fr["notify_key"]
                assert validate_final_report_envelope(host_fr) == []

                # Host-level machine-local config (0600) makes factories with NO [inbox] section default-ON
                bare_fac = FactoryRef(name="bare", root=state_dir / "factories" / "bare")
                bare_fac.root.mkdir(parents=True, exist_ok=True)
                write_factory_config(bare_fac, {"name": "bare"})
                bare_proj_on = ProjectRef(id=10, factory=bare_fac, slug="api", checkout=tmp_path / "api")
                bare_proj_off = ProjectRef(id=11, factory=bare_fac, slug="secret-proj", checkout=tmp_path / "secret-proj")
                write_project_file(bare_proj_on, {"slug": "api"})
                write_project_file(bare_proj_off, {"slug": "secret-proj", "inbox": {"enabled": False}})

                optout_fac = FactoryRef(name="optout", root=state_dir / "factories" / "optout")
                optout_fac.root.mkdir(parents=True, exist_ok=True)
                write_factory_config(
                    optout_fac,
                    {
                        "name": "optout",
                        "inbox": {"enabled": False},
                    },
                )
                optout_proj = ProjectRef(id=12, factory=optout_fac, slug="svc", checkout=tmp_path / "svc")
                write_project_file(optout_proj, {"slug": "svc"})

                assert is_host_inbox_enabled() is False
                assert is_inbox_enabled_for_paths(bare_fac.config_path, bare_proj_on.config_path) is False

                hpath = write_host_inbox_config(
                    url="https://inbox.example.com/",
                    host_id="h_macmini",
                    host_label="Mac Mini",
                    bearer_token="rw_host_tok_secret_12345",
                    connected_at="2026-12-19T07:00:00Z",
                )
                assert hpath == host_inbox_path()
                assert stat.S_IMODE(hpath.stat().st_mode) == 0o600
                assert is_host_inbox_enabled() is True
                hcfg = read_host_inbox_config(strict=True)
                assert hcfg is not None and hcfg["url"] == "https://inbox.example.com" and hcfg["host_id"] == "h_macmini"

                # Bare factory (no [inbox]) is now enabled by default!
                assert is_inbox_enabled_for_paths(bare_fac.config_path, bare_proj_on.config_path) is True
                eff_bare = resolve_effective_inbox_policy(bare_fac, bare_proj_on)
                assert eff_bare["mode"] == "host"
                assert eff_bare["enabled"] is True
                assert eff_bare["host_id"] == "h_macmini"
                assert eff_bare["host_label"] == "Mac Mini"
                assert eff_bare["url"] == "https://inbox.example.com"
                assert eff_bare["recipient"] == "Mac Mini"
                assert eff_bare["factory_opted_out"] is False
                assert eff_bare["project_opted_out"] is False

                # Project opt-out wins over host connection
                assert is_inbox_enabled_for_paths(bare_fac.config_path, bare_proj_off.config_path) is False
                eff_poff = resolve_effective_inbox_policy(bare_fac, bare_proj_off)
                assert eff_poff["mode"] == "host"
                assert eff_poff["enabled"] is False
                assert eff_poff["project_opted_out"] is True

                # Factory opt-out wins over host connection
                assert is_inbox_enabled_for_paths(optout_fac.config_path, optout_proj.config_path) is False
                eff_foff = resolve_effective_inbox_policy(optout_fac, optout_proj)
                assert eff_foff["mode"] == "host"
                assert eff_foff["enabled"] is False
                assert eff_foff["factory_opted_out"] is True

                # Disconnecting removes local/inbox.toml and reverts bare factory to disabled
                assert clear_host_inbox_config() is True
                assert clear_host_inbox_config() is False
                assert is_host_inbox_enabled() is False
                assert is_inbox_enabled_for_paths(bare_fac.config_path, bare_proj_on.config_path) is False
                assert resolve_effective_inbox_policy(bare_fac, bare_proj_on)["mode"] == "none"

    def test_inbox_ingest_v1_contract_session_title_field(self) -> None:
        assert "title" in INBOX_ALLOWED_FIELDS
        assert "title" in INBOX_DEFAULT_FIELDS

        schema = inbox_contract_schema()
        assert "title" in schema["allowed_fields"]
        assert "title" in schema["default_fields"]
        assert schema["session_title"]["max_chars"] == 100
        assert schema["session_title"]["single_line"] is True

        base_kwargs = dict(
            factory="personal",
            project="personal/runweld",
            task_id="inbox-title",
            folder="2026-12-23-inbox-title",
            recipient="oleg",
            seq=1,
            status="active",
            stage="plan",
            display_state="running",
            created_at="2026-12-23T10:00:00Z",
            sent_at="2026-12-23T10:01:00Z",
            goal="Full multi-line goal\nwith /Users/olegato/secret/repo details",
        )

        # Default fields include sanitized title
        session_with_title = build_session_payload(
            **base_kwargs,
            title="Short title for /Users/olegato/app",
            forbidden_roots=["/Users/olegato/app"],
        )
        assert "title" in session_with_title
        assert "/Users/olegato/app" not in session_with_title["title"]
        assert validate_session_payload(session_with_title) == []

        # Excluding title omits it cleanly
        session_no_title = build_session_payload(
            **base_kwargs,
            title="Hidden title",
            selected_fields=["goal", "summary"],
        )
        assert "title" not in session_no_title
        assert validate_session_payload(session_no_title, allowed_fields=["goal", "summary"]) == []

        # Reject overlong or multiline title in Session validation and builder
        bad_long = copy.deepcopy(session_with_title)
        bad_long["title"] = "X" * 101
        long_errs = validate_session_payload(bad_long)
        assert any("title" in e and "100" in e for e in long_errs), long_errs

        bad_multi = copy.deepcopy(session_with_title)
        bad_multi["title"] = "Line 1\nLine 2"
        multi_errs = validate_session_payload(bad_multi)
        assert any("title" in e for e in multi_errs), multi_errs

        assert_raises_runweld(
            lambda: build_session_payload(**base_kwargs, title="Y" * 101),
            "invalid-inbox-payload",
        )
        assert_raises_runweld(
            lambda: build_session_payload(**base_kwargs, title="First\nSecond"),
            "invalid-inbox-payload",
        )

        # Valid <=100-char title whose redaction expands past 100 chars is re-bounded cleanly
        expanded_path_title = ("A" * 90) + " /tmp/a"
        assert len(expanded_path_title) <= 100
        bounded_path_sess = build_session_payload(**base_kwargs, title=expanded_path_title)
        assert isinstance(bounded_path_sess["title"], str)
        assert len(bounded_path_sess["title"]) <= 100
        assert "/tmp/a" not in bounded_path_sess["title"]
        assert validate_session_payload(bounded_path_sess) == []

        expanded_secret_title = ("B" * 94) + " tok1"
        assert len(expanded_secret_title) <= 100
        bounded_secret_sess = build_session_payload(
            **base_kwargs,
            title=expanded_secret_title,
            secrets=["tok1"],
        )
        assert isinstance(bounded_secret_sess["title"], str)
        assert len(bounded_secret_sess["title"]) <= 100
        assert "tok1" not in bounded_secret_sess["title"]
        assert validate_session_payload(bounded_secret_sess, secrets=["tok1"]) == []

    def test_inbox_ingest_v1_contract_extended_schema(self) -> None:
        expected_fields = [
            "title",
            "goal",
            "reason",
            "progress",
            "questions",
            "qa",
            "summary",
            "spec",
            "run_config",
            "commits",
            "checks",
            "screenshots",
            "integration",
            "stats",
        ]
        assert list(INBOX_ALLOWED_FIELDS) == expected_fields
        assert list(INBOX_DEFAULT_FIELDS) == expected_fields

        schema = inbox_contract_schema()
        assert schema["contract_version"] == 1
        assert schema["allowed_fields"] == expected_fields
        assert schema["default_fields"] == expected_fields
        assert "attachments_mode" in schema["session_optional_envelope_fields"]
        assert schema["session_attachments_mode"]["optional"] is True
        assert schema["session_attachments_mode"]["enum"] == ["inline", "none"]
        assert schema["session_attachments_mode"]["default"] == "inline"

        phase_props = schema["session_progress"]["phases"]["items"]["properties"]
        assert "summary" in phase_props
        assert "commits" in phase_props
        assert schema["session_progress"]["rounds"]["type"] == "integer"
        assert schema["session_progress"]["round_items"]["optional"] is True

        for key in (
            "session_qa",
            "session_spec",
            "session_run_config",
            "session_commits",
            "session_checks",
            "session_screenshots",
        ):
            assert key in schema, f"missing {key} in inbox_contract_schema()"
            assert schema[key]["optional"] is True

        assert schema["forbidden_data"]["forbids_shell_commands"] is True
        assert "checks.commands" in schema["forbidden_data"]["shell_commands_exceptions"]
        assert "checks.commands[*].command" in schema["forbidden_data"]["shell_commands_exceptions"]

    def test_inbox_ingest_v1_contract_staged_fields_and_attachments(self) -> None:
        png = make_png()
        png_b64 = base64.b64encode(png).decode("ascii")
        png_sha = hashlib.sha256(png).hexdigest()
        secret_val = "rwi_staged_secret_777"

        base_kwargs = dict(
            factory="personal",
            project="personal/runweld",
            task_id="inbox-session-v1",
            folder="2026-12-26-inbox-session-v1",
            recipient="oleg",
            seq=4,
            status="active",
            stage="human-gate",
            display_state="waiting",
            created_at="2026-12-26T10:00:00Z",
            updated_at="2026-12-26T10:05:00Z",
            sent_at="2026-12-26T10:06:00Z",
        )
        qa_items = [
            {"question": "Ship to /Users/alice/app?", "status": "waiting", "body": None},
            {
                "question": "Use token?",
                "status": "answered",
                "body": f"Use env var instead of {secret_val}",
            },
        ]
        spec_items = [
            {
                "name": "inbox#ingest-v1-contract",
                "kind": "updated",
                "body": "Extend Session payload for /Users/alice/app",
            },
            {
                "name": "inbox#old-rule",
                "kind": "removed",
                "body": "",
            },
        ]
        run_config = {
            "profile": "default",
            "build": "agy / gemini-4-neon / medium",
            "review": "agy / gemini-4-neon / high",
            "judge": "agy / gemini-4-neon / high",
            "integration": "ff-only -> main",
            "max_rounds": 3,
        }
        commits = [
            {
                "sha": "1111111222222233333334444444555555566666",
                "subject": "feat: add session fields",
                "phase_id": 1,
                "files": [
                    {
                        "path": "src/runweld/core/inbox.py",
                        "old_path": None,
                        "status": "modified",
                        "additions": 10,
                        "deletions": 2,
                        "binary": False,
                        "patch": f"@@ -1 +1 @@\n-old /Users/alice/app/x\n+new {secret_val}\n",
                    }
                ],
            }
        ]
        checks = {
            "commands": [
                {
                    "command": "scripts/test test/inbox/test_inbox_contract.py",
                    "in_full": True,
                    "in_required": True,
                    "status": "passed",
                    "exit_code": 0,
                    "detail": "ok in /Users/alice/app",
                }
            ],
            "done_cases": [
                {
                    "id": "Done 1",
                    "label": "Schema renders offline",
                    "status": "passed",
                    "detail": "Verified",
                    "attachment_unavailable": False,
                    "attachment_note": None,
                }
            ],
        }
        screenshots = {
            "items": [
                {
                    "id": "proto-1",
                    "name": "proto.png",
                    "caption": "Prototype from /Users/alice/app",
                    "kind": "prototype",
                    "status": "available",
                    "source_case": None,
                    "unavailable_reason": None,
                    "mime_type": "image/png",
                    "size_bytes": len(png),
                    "sha256": png_sha,
                    "data_base64": png_b64,
                },
                {
                    "id": "final-1",
                    "name": "final.png",
                    "caption": "Final screen",
                    "kind": "final",
                    "status": "available",
                    "source_case": "Done 1",
                    "unavailable_reason": None,
                    "mime_type": "image/png",
                    "size_bytes": len(png),
                    "sha256": png_sha,
                    "data_base64": png_b64,
                },
            ],
            "note": "Captured for /Users/alice/app",
        }

        # Inline mode preserves validated screenshot bytes and sanitized commit diffs
        inline_payload = build_session_payload(
            **base_kwargs,
            attachments_mode="inline",
            qa=qa_items,
            spec=spec_items,
            run_config=run_config,
            commits=commits,
            checks=checks,
            screenshots=screenshots,
            forbidden_roots=["/Users/alice/app"],
            secrets=[secret_val],
        )
        assert inline_payload["attachments_mode"] == "inline"
        assert validate_session_payload(
            inline_payload,
            forbidden_roots=["/Users/alice/app"],
            secrets=[secret_val],
        ) == []
        assert "/Users/alice" not in inline_payload["qa"][0]["question"]
        assert secret_val not in inline_payload["qa"][1]["body"]
        assert "/Users/alice" not in inline_payload["commits"][0]["files"][0]["patch"]
        assert secret_val not in inline_payload["commits"][0]["files"][0]["patch"]
        assert inline_payload["screenshots"]["items"][0]["data_base64"] == png_b64
        assert inline_payload["screenshots"]["items"][1]["kind"] == "final"

        # None mode strips only screenshot bytes to schema-valid unavailable entries while preserving diffs
        none_payload = build_session_payload(
            **base_kwargs,
            attachments_mode="none",
            qa=qa_items,
            spec=spec_items,
            run_config=run_config,
            commits=commits,
            checks=checks,
            screenshots=screenshots,
            forbidden_roots=["/Users/alice/app"],
            secrets=[secret_val],
        )
        assert none_payload["attachments_mode"] == "none"
        assert validate_session_payload(
            none_payload,
            forbidden_roots=["/Users/alice/app"],
            secrets=[secret_val],
        ) == []
        for item in none_payload["screenshots"]["items"]:
            assert item["status"] == "unavailable"
            assert item["data_base64"] is None
            assert item["mime_type"] is None
            assert item["size_bytes"] is None
            assert item["sha256"] is None
            assert item["unavailable_reason"]
        assert "@@ -1 +1 @@" in none_payload["commits"][0]["files"][0]["patch"]

        # Validator rejects available screenshot when attachments_mode == "none"
        bad_none = copy.deepcopy(inline_payload)
        bad_none["attachments_mode"] = "none"
        assert any("attachments_mode" in err or "stripped" in err for err in validate_session_payload(bad_none))

        # Excluding new fields omits them cleanly
        minimal = build_session_payload(
            **base_kwargs,
            selected_fields=["goal", "summary"],
            qa=qa_items,
            spec=spec_items,
            run_config=run_config,
            commits=commits,
            checks=checks,
            screenshots=screenshots,
        )
        for omitted in ("qa", "spec", "run_config", "commits", "checks", "screenshots"):
            assert omitted not in minimal
        assert validate_session_payload(minimal, allowed_fields=["goal", "summary"]) == []

        # Reject malformed staged fields
        bad_qa = copy.deepcopy(inline_payload)
        bad_qa["qa"] = [{"question": "Q", "status": "pending", "body": None}]
        assert any("qa[0].status" in err for err in validate_session_payload(bad_qa))

        bad_spec = copy.deepcopy(inline_payload)
        bad_spec["spec"] = [{"name": "a#b", "kind": "modified", "body": "x"}]
        assert any("spec[0].kind" in err for err in validate_session_payload(bad_spec))

        bad_rc = copy.deepcopy(inline_payload)
        bad_rc["run_config"]["max_rounds"] = True
        assert any("run_config.max_rounds" in err for err in validate_session_payload(bad_rc))

        bad_shot_kind = copy.deepcopy(inline_payload)
        del bad_shot_kind["screenshots"]["items"][0]["kind"]
        assert any("screenshots.items[0].kind" in err for err in validate_session_payload(bad_shot_kind))

        bad_shot_dup = copy.deepcopy(inline_payload)
        bad_shot_dup["screenshots"]["items"][1]["id"] = "proto-1"
        assert any("duplicate screenshot id" in err for err in validate_session_payload(bad_shot_dup))

    def test_inbox_ingest_v1_contract_scoped_command_key_safety(self) -> None:
        base = build_session_payload(
            factory="personal",
            project="personal/runweld",
            task_id="cmd-safety",
            folder="2026-12-26-cmd-safety",
            recipient="oleg",
            seq=1,
            status="active",
            stage="human-gate",
            display_state="waiting",
            created_at="2026-12-26T10:00:00Z",
            sent_at="2026-12-26T10:01:00Z",
            checks={
                "commands": [
                    {
                        "command": "scripts/check",
                        "in_full": True,
                        "in_required": True,
                        "status": "passed",
                        "exit_code": 0,
                        "detail": None,
                    }
                ],
                "done_cases": [],
            },
        )
        assert validate_session_payload(base) == []

        # Forbidden `command` / `commands` outside checks.commands[*].command are rejected
        bad_progress_cmds = copy.deepcopy(base)
        bad_progress_cmds["progress"] = {"commands": ["ls"]}
        assert any("forbidden payload key" in err for err in validate_session_payload(bad_progress_cmds))

        bad_progress_cmd = copy.deepcopy(base)
        bad_progress_cmd["progress"] = {"command": "ls"}
        assert any("forbidden payload key" in err for err in validate_session_payload(bad_progress_cmd))

        bad_checks_cmd = copy.deepcopy(base)
        bad_checks_cmd["checks"]["command"] = "ls"
        assert any("forbidden payload key" in err for err in validate_session_payload(bad_checks_cmd))

        # Other forbidden keys (e.g. pid) remain rejected inside checks
        bad_checks_pid = copy.deepcopy(base)
        bad_checks_pid["checks"]["pid"] = 999
        assert any("forbidden payload key 'pid'" in err for err in validate_session_payload(bad_checks_pid))

        bad_cmd_pid = copy.deepcopy(base)
        bad_cmd_pid["checks"]["commands"][0]["pid"] = 999
        assert any("forbidden payload key 'pid'" in err for err in validate_session_payload(bad_cmd_pid))

        # Local paths and secrets inside checks.commands are rejected
        bad_cmd_path = copy.deepcopy(base)
        bad_cmd_path["checks"]["commands"][0]["command"] = "/Users/alice/bin/test"
        assert any("forbidden local path" in err for err in validate_session_payload(bad_cmd_path))

        bad_cmd_bearer = copy.deepcopy(base)
        bad_cmd_bearer["checks"]["commands"][0]["detail"] = "Authorization: Bearer super_secret_token_12345"
        assert any("forbidden bearer token" in err for err in validate_session_payload(bad_cmd_bearer))

    def test_inbox_phase_snapshots_summary_commits_round_items_and_legacy_v1(self) -> None:
        # 1. Extended progress with phase summary, commits, integer rounds, and round_items
        payload = build_session_payload(
            factory="personal",
            project="personal/runweld",
            task_id="phase-ext",
            folder="2026-12-26-phase-ext",
            recipient="oleg",
            seq=2,
            status="active",
            stage="build",
            display_state="running",
            created_at="2026-12-26T10:00:00Z",
            sent_at="2026-12-26T10:02:00Z",
            progress={
                "phases_total": 2,
                "phases_done": 1,
                "current_phase": {"n": 2, "title": "Wire engine", "status": "in progress"},
                "review_cycles": 1,
                "rounds": 1,
                "attempts": 2,
                "phases": [
                    {
                        "id": 1,
                        "title": "Contract",
                        "status": "done",
                        "waits": [],
                        "summary": "Added Session v1 contract",
                        "commits": ["abcdef1234567890"],
                    },
                    {
                        "id": 2,
                        "title": "Wire engine",
                        "status": "in progress",
                        "waits": [1],
                        "summary": None,
                        "commits": [],
                    },
                ],
                "round_items": [
                    {
                        "id": 1,
                        "source": "review",
                        "status": "done",
                        "summary": "Fixed edge case in validator",
                    }
                ],
            },
        )
        assert validate_session_payload(payload) == []

        # Reject invalid phase summary, invalid commit SHA, and malformed round_items
        bad_summary = copy.deepcopy(payload)
        bad_summary["progress"]["phases"][0]["summary"] = 123
        assert any("progress.phases[0].summary" in err for err in validate_session_payload(bad_summary))

        bad_sha = copy.deepcopy(payload)
        bad_sha["progress"]["phases"][0]["commits"] = ["not-a-sha"]
        assert any("progress.phases[0].commits[0]" in err for err in validate_session_payload(bad_sha))

        bad_round_items = copy.deepcopy(payload)
        bad_round_items["progress"]["round_items"] = [{"id": 0, "source": "review", "status": "done", "summary": "x"}]
        assert any("progress.round_items[0].id" in err for err in validate_session_payload(bad_round_items))

        # 2. Legacy v1 payload omitting attachments_mode, phase summary/commits, round_items, and all 6 new fields
        legacy_v1 = {
            "contract_version": 1,
            "kind": "session",
            "letter_id": "personal/runweld:2026-12-26-legacy-v1",
            "recipient": "oleg",
            "factory": "personal",
            "project": "personal/runweld",
            "task_id": "legacy-v1",
            "folder": "2026-12-26-legacy-v1",
            "seq": 1,
            "sent_at": "2026-12-26T10:00:00Z",
            "status": "active",
            "stage": "build",
            "display_state": "running",
            "updated_at": "2026-12-26T10:00:00Z",
            "created_at": "2026-12-26T09:50:00Z",
            "last_activity_at": "2026-12-26T09:59:00Z",
            "final_report_status": None,
            "final_report_revision": None,
            "notify_hint": "none",
            "notify_key": "session:personal/runweld:2026-12-26-legacy-v1:none:build:running",
            "goal": "Legacy goal",
            "progress": {
                "phases_total": 1,
                "phases_done": 0,
                "current_phase": {"n": 1, "title": "Only phase", "status": "in progress"},
                "review_cycles": 0,
                "rounds": 0,
                "attempts": 1,
                "phases": [
                    {"id": 1, "title": "Only phase", "status": "in progress", "waits": []},
                ],
            },
            "questions": [],
        }
        assert validate_session_payload(legacy_v1) == []

    def test_inbox_ingest_v1_contract_scoped_data_base64_safety(self) -> None:
        secret = "super_secret_token_999999"
        forbidden_root = "/Users/alice/private/repo"
        png = make_png()
        png_b64 = base64.b64encode(png).decode("ascii")
        png_sha = hashlib.sha256(png).hexdigest()

        base = build_session_payload(
            factory="personal",
            project="personal/runweld",
            task_id="b64-safety",
            folder="2026-12-26-b64-safety",
            recipient="oleg",
            seq=1,
            status="active",
            stage="human-gate",
            display_state="waiting",
            created_at="2026-12-26T10:00:00Z",
            sent_at="2026-12-26T10:01:00Z",
            screenshots={
                "items": [
                    {
                        "id": "shot-1",
                        "name": "shot.png",
                        "caption": "Valid screenshot",
                        "kind": "final",
                        "status": "available",
                        "source_case": None,
                        "unavailable_reason": None,
                        "mime_type": "image/png",
                        "size_bytes": len(png),
                        "sha256": png_sha,
                        "data_base64": png_b64,
                    }
                ],
                "note": None,
            },
            forbidden_roots=[forbidden_root],
            secrets=[secret],
        )
        assert validate_session_payload(base, forbidden_roots=[forbidden_root], secrets=[secret]) == []
        assert base["screenshots"]["items"][0]["data_base64"] == png_b64

        # `data_base64` nested inside free-form dicts (`stats`, `progress`, `integration`) must NOT skip safety checks
        for field in ("stats", "progress", "integration"):
            tampered = copy.deepcopy(base)
            tampered[field] = {
                "data_base64": {
                    "command": "rm -rf /",
                    "commands": ["cat /etc/passwd"],
                    "pid": 4242,
                    "path": f"{forbidden_root}/secret.txt",
                    "token": f"Bearer {secret}",
                }
            }
            errs = validate_session_payload(tampered, forbidden_roots=[forbidden_root], secrets=[secret])
            assert any("forbidden payload key 'command'" in e for e in errs), (field, errs)
            assert any("forbidden payload key 'commands'" in e for e in errs), (field, errs)
            assert any("forbidden payload key 'pid'" in e for e in errs), (field, errs)
            assert any("forbidden local path" in e for e in errs), (field, errs)
            assert any("forbidden secret value" in e or "forbidden bearer token" in e for e in errs), (field, errs)

        # `build_session_payload` must sanitize string values under `data_base64` outside `screenshots.items[*].data_base64`
        sanitized = build_session_payload(
            factory="personal",
            project="personal/runweld",
            task_id="b64-sanitize",
            folder="2026-12-26-b64-sanitize",
            recipient="oleg",
            seq=2,
            status="active",
            stage="build",
            display_state="running",
            created_at="2026-12-26T10:00:00Z",
            sent_at="2026-12-26T10:01:00Z",
            stats={"data_base64": f"Edited {forbidden_root}/src/app.py with {secret}"},
            forbidden_roots=[forbidden_root],
            secrets=[secret],
        )
        assert forbidden_root not in sanitized["stats"]["data_base64"]
        assert secret not in sanitized["stats"]["data_base64"]
        assert "src/app.py" in sanitized["stats"]["data_base64"]
        assert validate_session_payload(sanitized, forbidden_roots=[forbidden_root], secrets=[secret]) == []

    def test_inbox_session_progress_round_items_scrubbing_matches_final_report(self) -> None:
        from runweld.workflow.final_report import collect_task_rounds

        secret = "round_secret_token_999"
        roots = ["/Users/alice/wt", "/workspace/repo"]
        st = {
            "plan": {"phases": []},
            "rounds": [
                {
                    "n": 1,
                    "kind": "human",
                    "status": "done",
                    "report": {"became": f"Fixed /Users/alice/wt/src/app.py with {secret}"},
                },
                {
                    "n": 2,
                    "kind": "human",
                    "status": "done",
                    "report": {"became": "/workspace/repo/"},
                },
            ],
        }
        expected_rounds = collect_task_rounds(st, forbidden_roots=roots, secrets=[secret])
        progress = _build_session_progress(st, [], forbidden_roots=roots, secrets=[secret])
        assert progress["round_items"] == expected_rounds
        assert progress["round_items"][0]["summary"] == "Fixed src/app.py with [redacted]"
        assert progress["round_items"][1]["summary"] == "Round 2 (human, done)"

        payload = build_session_payload(
            factory="personal",
            project="personal/runweld",
            task_id="round-scrub",
            folder="2026-12-26-round-scrub",
            recipient="oleg",
            seq=1,
            status="active",
            stage="build",
            display_state="running",
            created_at="2026-12-26T10:00:00Z",
            sent_at="2026-12-26T10:01:00Z",
            progress=progress,
            forbidden_roots=roots,
            secrets=[secret],
        )
        assert validate_session_payload(payload, forbidden_roots=roots, secrets=[secret]) == []


if __name__ == "__main__":
    unittest.main()
