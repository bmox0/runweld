"""Asynchronous, isolated, recoverable Final Report generation engine (Layer 3)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
import copy
import fcntl
import json
import os
from pathlib import Path
import pwd
from typing import Any

from runweld.core.final_report import (
    assemble_final_report,
    redact_report_secrets,
    sanitize_text,
    validate_final_report,
    validate_reporter_narrative,
)
from runweld.core.io import atomic_write_text, read_direct_bytes, read_task_text
from runweld.core.models import TaskRef, state_dir
from runweld.core.schema import resolve_role_executor, utc_now
from runweld.core.structured import extract_json_object
from runweld.engine.herdr import ensure_hc_running
from runweld.engine.worker import run_worker, worker_result_path
from runweld.errors import RunweldError
from runweld.guides.loader import package_repo_root, read_guide_file
from runweld.prompts import render_prompt
from runweld.runners import DEFAULT_REGISTRY, RunEvent, RunRequest, RunResult
from runweld.runners.base import resolve_binary
from runweld.state import db
from runweld.state.repos import resource_slots
from runweld.state.store import effective_task_run, executor_selection, load_state
from runweld.workflow.final_report import (
    publish_final_report_document,
    task_forbidden_roots,
    task_report_secrets,
)
from runweld.workflow.finish import _check_doc_against_task_state

_MAX_CONTEXT_FILE_CHARS = 4000
_MAX_REPAIR_TURNS = 1


def _driver_meta_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir / ".final-report-driver.json"


def _driver_lock_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir / ".final-report.lock"


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(read_direct_bytes(path))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def live_report_driver_pid(task_ref: TaskRef) -> int | None:
    """Return the live PID of a report driver currently working on `task_ref`, if any."""
    meta = _read_json_dict(_driver_meta_path(task_ref))
    pid, token = meta.get("pid"), meta.get("token")
    if isinstance(pid, int) and token and db.pid_matches(pid, token):
        return pid
    return None


@contextmanager
def _report_lock(task_ref: TaskRef) -> Iterator[None]:
    task_ref.task_dir.mkdir(parents=True, exist_ok=True)
    with _driver_lock_path(task_ref).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = db.process_start_token(os.getpid())
        atomic_write_text(
            _driver_meta_path(task_ref),
            json.dumps({"pid": os.getpid(), "token": token}) + "\n",
            mode=0o600,
        )
        try:
            yield
        finally:
            with suppress(OSError):
                _driver_meta_path(task_ref).unlink(missing_ok=True)


def _bin_runweld() -> str:
    return str((package_repo_root() / "bin" / "runweld").resolve())


def _reporter_env(task_ref: TaskRef) -> dict[str, str]:
    """Minimal credential-free environment for the isolated reporter worker."""
    home = os.environ.get("HOME") or str(Path(pwd.getpwuid(os.getuid()).pw_dir))
    bin_dir = str((package_repo_root() / "bin").resolve())
    cur_path = os.environ.get("PATH", os.defpath)
    path_val = f"{bin_dir}:{cur_path}" if bin_dir not in cur_path.split(":") else cur_path
    env: dict[str, str] = {
        "HOME": home,
        "PATH": path_val,
        "RUNWELD_STATE_DIR": str(state_dir()),
        "RUNWELD_PROJECT_KEY": task_ref.project.key,
        "RUNWELD_TASK_ID": task_ref.task_id,
    }
    for passthrough in ("LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        val = os.environ.get(passthrough)
        if val:
            env[passthrough] = val
    return env


def _durable_context_block(
    task_ref: TaskRef,
    *,
    forbidden_roots: list[str],
    secrets: tuple[str, ...] = (),
) -> str:
    """Collect sanitized excerpts from durable task markdown files only (no worktree/code/briefs/logs)."""
    blocks: list[str] = []
    for fname, heading in (
        ("spec.md", "Spec"),
        ("plan.md", "Plan"),
        ("summary.md", "Plan Summary"),
        ("guide.md", "Human Review Guide"),
        ("handoff.md", "Handoff"),
    ):
        path = task_ref.task_dir / fname
        if not path.is_file() or path.is_symlink():
            continue
        try:
            raw = read_task_text(path, direct=True).strip()
        except (OSError, UnicodeError, RunweldError):
            continue
        if not raw:
            continue
        sanitized = redact_report_secrets(
            sanitize_text(raw, forbidden_roots=forbidden_roots),
            *secrets,
        ).strip()
        if len(sanitized) > _MAX_CONTEXT_FILE_CHARS:
            sanitized = sanitized[:_MAX_CONTEXT_FILE_CHARS].rstrip() + "\n...[truncated]"
        blocks.append(f"### {heading} (`{fname}`)\n\n{sanitized}")
    if not blocks:
        return ""
    return "## Durable Task Documents (Sanitized)\n\n" + "\n\n".join(blocks)


def _format_correction_block(errors: list[str], previous_text: str) -> str:
    lines = [
        "## Validation errors to fix (Targeted Correction)",
        "",
        "Your previous response failed strict contract validation. Fix **every** violation listed below and return a valid JSON object:",
        "",
    ]
    for err in errors[:15]:
        lines.append(f"- {err}")
    snippet = (previous_text or "").strip()
    if snippet:
        if len(snippet) > 1500:
            snippet = snippet[:1500] + "\n...[truncated]"
        lines.extend(["", "Previous response excerpt:", "```", snippet, "```"])
    return "\n".join(lines)


def _parse_assignment(attempt: dict[str, Any]) -> dict[str, Any]:
    try:
        raw = json.loads(attempt.get("assignment_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _generation_attempts(task_ref: TaskRef, generation_id: str) -> list[dict[str, Any]]:
    from runweld.engine.supervisor import is_unstarted_dispatch

    out: list[dict[str, Any]] = []
    for att in db.list_attempts(task_ref.pk):
        if att.get("role") != "reporter" or is_unstarted_dispatch(att):
            continue
        meta = _parse_assignment(att)
        if meta.get("schema") == "final_report" and meta.get("generation_id") == generation_id:
            out.append(att)
    return out


def _fail_report(
    task_ref: TaskRef,
    generation_id: str,
    cause: str,
    *,
    forbidden_roots: list[str],
    secrets: tuple[str, ...] = (),
    attempt_id: int | None = None,
) -> dict[str, Any] | None:
    """Transition only the final report to `failed` with a sanitized cause and retry hint."""
    hint = f"Retry with `runweld finish report {task_ref.task_id}`."
    clean = redact_report_secrets(
        sanitize_text(str(cause or "Final report generation failed").strip(), forbidden_roots=forbidden_roots),
        *secrets,
    )
    if f"finish report {task_ref.task_id}" not in clean:
        clean = f"{clean.rstrip('.')} — {hint}"
    with db.transaction():
        rec = db.get_final_report_record(task_ref.pk)
        if rec is None or rec["generation_id"] != generation_id or rec["status"] not in ("pending", "running"):
            return rec
        _doc, meta = publish_final_report_document(
            task_ref,
            status="failed",
            revision=int(rec["revision"]) + 1,
            recorded_facts=rec["recorded_facts"],
            candidates=None,
            narrative=None,
            mode=None,
            generated_at=None,
            error=clean,
            generation_id=generation_id,
            requested_at=rec["requested_at"],
            attempt_id=attempt_id if attempt_id is not None else rec["attempt_id"],
            forbidden_roots=forbidden_roots,
            secrets=secrets,
            save_candidates=False,
        )
        return meta


def _mark_report_running(
    task_ref: TaskRef,
    generation_id: str,
    attempt_id: int,
    *,
    forbidden_roots: list[str],
    secrets: tuple[str, ...] = (),
) -> None:
    """Set final report status to `running` ONLY after confirmed `hc` worker start."""
    with db.transaction():
        rec = db.get_final_report_record(task_ref.pk)
        if rec is None or rec["generation_id"] != generation_id:
            return
        if rec["status"] == "running" and rec["attempt_id"] == attempt_id:
            return
        if rec["status"] not in ("pending", "running"):
            return
        publish_final_report_document(
            task_ref,
            status="running",
            revision=int(rec["revision"]) + 1,
            recorded_facts=rec["recorded_facts"],
            candidates=None,
            narrative=None,
            mode=None,
            generated_at=None,
            error=None,
            generation_id=generation_id,
            requested_at=rec["requested_at"],
            attempt_id=attempt_id,
            forbidden_roots=forbidden_roots,
            secrets=secrets,
            save_candidates=False,
        )


def _facts_for_reporter_prompt(recorded_facts: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of `recorded_facts` omitting raw `files[].patch` bodies for the Reporter LLM prompt."""
    facts_copy = copy.deepcopy(recorded_facts)
    commits = facts_copy.get("commits")
    if isinstance(commits, list):
        for commit in commits:
            if not isinstance(commit, dict):
                continue
            files = commit.get("files")
            if isinstance(files, list):
                commit["files"] = [
                    {k: v for k, v in f.items() if k != "patch"} if isinstance(f, dict) else f
                    for f in files
                ]
    return facts_copy


def _validate_candidate_narrative(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    narrative: Any,
    recorded_facts: dict[str, Any],
    candidates: list[dict[str, Any]],
    revision: int,
    forbidden_roots: list[str],
    secrets: tuple[str, ...] | None = None,
    self_check: dict[str, Any] | None = None,
) -> list[str]:
    """Independently validate narrative, assembled draft, recorded facts, and candidate evidence."""
    resolved_secrets = task_report_secrets(task_ref) if secrets is None else secrets
    cand_ids = {str(c["id"]) for c in candidates if isinstance(c, dict) and c.get("id")}
    errors = validate_reporter_narrative(
        narrative,
        candidate_ids=cand_ids,
        forbidden_roots=forbidden_roots,
        secrets=resolved_secrets,
    )
    if not errors:
        try:
            draft = assemble_final_report(
                task_id=task_ref.task_id,
                project=task_ref.project.key,
                recorded_facts=recorded_facts,
                candidates=candidates,
                narrative=narrative,
                status="ready",
                revision=revision,
                mode="agent",
                generated_at=utc_now(),
                error=None,
                forbidden_roots=forbidden_roots,
                secrets=resolved_secrets,
            )
        except RunweldError as exc:
            errors.append(str(exc.message))
        else:
            errors.extend(
                validate_final_report(
                    draft,
                    expected_facts=recorded_facts,
                    candidates=candidates,
                    expected_task_id=task_ref.task_id,
                    expected_project=task_ref.project.key,
                    forbidden_roots=forbidden_roots,
                    secrets=resolved_secrets,
                )
            )
            errors.extend(
                _check_doc_against_task_state(
                    draft,
                    st,
                    forbidden_roots=forbidden_roots,
                    secrets=resolved_secrets,
                )
            )
    if isinstance(self_check, dict) and self_check.get("ok") is False:
        for err in self_check.get("errors") or []:
            s = str(err).strip()
            if s and s not in errors:
                errors.append(s)
    return errors


def _publish_validated_result(
    task_ref: TaskRef,
    generation_id: str,
    attempt_id: int,
    narrative: dict[str, Any],
    *,
    candidates: list[dict[str, Any]],
    forbidden_roots: list[str],
    secrets: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Atomically publish the validated `ready` report and mark `attempt_id` applied once."""
    with db.transaction() as conn:
        cur_rec = db.get_final_report_record(task_ref.pk)
        if cur_rec is None or cur_rec["generation_id"] != generation_id or cur_rec["status"] not in ("pending", "running"):
            return cur_rec
        row = conn.execute(
            "SELECT applied_at FROM task_attempts WHERE task_pk = ? AND id = ?",
            (task_ref.pk, int(attempt_id)),
        ).fetchone()
        if row is not None and (row["applied_at"] or "").strip():
            return cur_rec
        _doc, meta = publish_final_report_document(
            task_ref,
            status="ready",
            revision=int(cur_rec["revision"]) + 1,
            recorded_facts=cur_rec["recorded_facts"],
            candidates=candidates,
            narrative=narrative,
            mode="agent",
            generated_at=utc_now(),
            error=None,
            generation_id=generation_id,
            requested_at=cur_rec["requested_at"],
            attempt_id=attempt_id,
            forbidden_roots=forbidden_roots,
            secrets=secrets,
            save_candidates=False,
            mark_attempt_applied=attempt_id,
        )
    if db.consume_inbox_wake_needed():
        with suppress(Exception):
            from runweld.engine.supervisor import wake_inbox_daemon

            wake_inbox_daemon()
    return meta


def _read_self_check(task_ref: TaskRef, attempt_id: int) -> dict[str, Any] | None:
    raw = _read_json_dict(worker_result_path(task_ref, attempt_id))
    sc = raw.get("self_check")
    return sc if isinstance(sc, dict) else None


def _fmt_executor(ec: dict[str, Any]) -> str:
    parts = [str(ec[k]) for k in ("provider", "model", "effort") if ec.get(k)]
    return " / ".join(parts) if parts else "(unset)"


async def _drive_final_report_async(
    task_ref: TaskRef,
    generation_id: str,
    *,
    runner_bins: dict[str, str] | None = None,
    hc_bin: str | None = None,
    outcome_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    from runweld.engine.supervisor import recover_unlaunched_agents

    st = load_state(task_ref)
    if st.get("status") != "merged":
        return None
    rec = db.get_final_report_record(task_ref.pk)
    if rec is None or rec["status"] not in ("pending", "running") or rec["generation_id"] != generation_id:
        return rec
    recover_unlaunched_agents(task_ref.pk)

    forbidden_roots = task_forbidden_roots(task_ref, st)
    secrets = task_report_secrets(task_ref)
    recorded_facts = rec["recorded_facts"]
    candidates = db.list_final_report_candidates(task_ref.pk, include_data=True)
    cand_meta = [
        {k: c.get(k) for k in ("id", "name", "kind", "status", "source_case", "unavailable_reason", "mime_type", "size_bytes")}
        for c in candidates
    ]

    attempts = _generation_attempts(task_ref, generation_id)
    # 1. If any attempt for this generation already applied, never apply twice.
    for att in attempts:
        if att.get("status") == "done" and (att.get("applied_at") or "").strip():
            return rec

    # 2. If a validated `done` attempt exists without `applied_at` (crash before commit), publish now.
    for att in reversed(attempts):
        if att.get("status") == "done" and not (att.get("applied_at") or "").strip():
            saved = json.loads(att.get("result_json") or "{}")
            narrative = saved.get("narrative") if isinstance(saved, dict) else None
            if isinstance(narrative, dict):
                return _publish_validated_result(
                    task_ref,
                    generation_id,
                    int(att["id"]),
                    narrative,
                    candidates=candidates,
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                )

    durable_context = _durable_context_block(task_ref, forbidden_roots=forbidden_roots, secrets=secrets)
    system_prompt = read_guide_file("agents/reporter.md")
    base_subkey = f"final-report-{generation_id[:12]}"
    scope = f"final-report:{generation_id}"

    repair_errors: list[str] = []
    previous_text = ""
    repair_of: int | None = None

    for turn in range(_MAX_REPAIR_TURNS + 1):
        subkey = base_subkey if turn == 0 else f"{base_subkey}-repair-{turn}"
        prior = next((a for a in reversed(attempts) if a.get("subkey") == subkey), None)

        if prior is not None and prior["status"] == "failed":
            rejected = json.loads(prior.get("result_json") or "{}")
            errs = rejected.get("repair_errors") if isinstance(rejected, dict) else None
            if errs and turn < _MAX_REPAIR_TURNS:
                repair_errors = [str(e) for e in errs]
                previous_text = str(rejected.get("text") or "")
                repair_of = int(prior["id"])
                continue
            return _fail_report(
                task_ref,
                generation_id,
                prior.get("error") or "Reporter attempt failed",
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                attempt_id=int(prior["id"]),
            )

        if prior is not None and prior["status"] == "stopped":
            if not (db.can_recover_stopped_result(prior) and worker_result_path(task_ref, int(prior["id"])).is_file()):
                return _fail_report(
                    task_ref,
                    generation_id,
                    "Reporter worker stopped before producing a result",
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                    attempt_id=int(prior["id"]),
                )

        # Deterministic isolated empty working directory per (task, generation, turn).
        isolated_cwd = task_ref.task_dir.resolve() / "logs" / f"reporter-{generation_id[:12]}-t{turn}"

        if prior is not None:
            attempt = {**prior, "recovered": True}
            recover_stopped = prior["status"] == "stopped"
            req = RunRequest(
                prompt="",
                cwd=isolated_cwd,
                model=prior["model"] or None,
                effort=prior["effort"] or None,
                read_only=True,
                no_tools=True,
                full_access=False,
                add_dirs=[],
                persist_session=False,
                resume_session=None,
            )
            extra_payload = None
        else:
            recover_stopped = False
            run_cfg, _src, _drifted = effective_task_run(task_ref.task_dir, st)
            if executor_selection(st, run_cfg)["state"] != "selected":
                return _fail_report(
                    task_ref,
                    generation_id,
                    "Reporter cannot start because the task closed without an executor selection",
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                )
            ec = resolve_role_executor(run_cfg, "reporter")
            provider = str(ec.get("provider") or "").strip()
            model = str(ec.get("model") or "").strip()
            effort = str(ec.get("effort") or "").strip()

            runner = DEFAULT_REGISTRY.get(provider)
            if runner is None:
                return _fail_report(
                    task_ref,
                    generation_id,
                    f"No CLI runner registered for reporter provider `{provider}`",
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                )
            bin_override = (runner_bins or {}).get(runner.name)
            binary = resolve_binary(runner.binary, bin_override)
            if not binary:
                return _fail_report(
                    task_ref,
                    generation_id,
                    f"Reporter CLI binary `{bin_override or runner.binary}` for provider `{runner.name}` not found in PATH",
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                )

            host = ensure_hc_running(hc_bin)
            if not host.get("server_running") or not host.get("path"):
                detail = host.get("error") or "local hc server is unavailable"
                return _fail_report(
                    task_ref,
                    generation_id,
                    f"Local herdr-core (hc) is unavailable: {detail}",
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                )

            correction_block = _format_correction_block(repair_errors, previous_text) if repair_errors else ""
            prompt_facts = _facts_for_reporter_prompt(recorded_facts)
            prompt = render_prompt(
                "reporter",
                task_id=task_ref.task_id,
                project=task_ref.project.key,
                executor=_fmt_executor(ec),
                outcome=str((recorded_facts.get("integration") or {}).get("outcome") or st.get("status") or ""),
                stage=str((recorded_facts.get("integration") or {}).get("stage") or st.get("stage") or ""),
                recorded_facts_json=json.dumps(prompt_facts, indent=2, ensure_ascii=False),
                candidates_json=json.dumps(cand_meta, indent=2, ensure_ascii=False),
                durable_context=durable_context,
                correction_block=correction_block,
            )
            assignment: dict[str, Any] = {
                "version": 11,
                "schema": "final_report",
                "scope": scope,
                "subkey": base_subkey,
                "generation_id": generation_id,
                "task_uid": task_ref.full_id,
                "before_head": "",
            }
            if repair_of is not None:
                assignment["repair_of"] = repair_of

            req = RunRequest(
                prompt=prompt,
                cwd=isolated_cwd,
                system_prompt=system_prompt,
                model=model or None,
                effort=effort or None,
                read_only=True,
                no_tools=True,
                full_access=False,
                add_dirs=[],
                persist_session=False,
                resume_session=None,
                env=_reporter_env(task_ref),
                binary_override=bin_override,
            )
            extra_payload = {
                "report_self_check": {
                    "task_pk": task_ref.pk,
                    "task_id": task_ref.task_id,
                    "project": task_ref.project.key,
                    "revision": int(rec["revision"]) + 1,
                    "bin_runweld": _bin_runweld(),
                    "forbidden_roots": forbidden_roots,
                }
            }

            from runweld.engine.slots import reserve_slot
            from runweld.engine.supervisor import DaemonPaused, report_dispatch_permit

            def reserve(
                _subkey: str = subkey,
                _runner: Any = runner,
                _model: str = model,
                _effort: str = effort,
                _assignment: dict[str, Any] = assignment,
            ) -> dict[str, Any]:
                current = db.get_final_report_meta(task_ref.pk) or {}
                if current.get("generation_id") != generation_id or current.get("status") not in ("pending", "running"):
                    raise RunweldError("report-generation-changed", "The report generation changed before Reporter admission")
                return db.insert_attempt(
                    task_ref.pk,
                    stage="finish",
                    subkey=_subkey,
                    role="reporter",
                    provider=_runner.name,
                    model=_model,
                    effort=_effort,
                    status="running",
                    session_id="",
                    owner_pid=os.getpid(),
                    assignment=_assignment,
                )
            try:
                attempt = await reserve_slot(
                    task_ref, kind="agents", stage="finish", role="reporter", subkey=subkey,
                    permit=report_dispatch_permit if os.environ.get("RUNWELD_REPORT_DRIVER") == "1" else nullcontext,
                    reserve=reserve, report_generation=generation_id,
                )
            except DaemonPaused:
                if outcome_state is not None:
                    outcome_state["paused"] = True
                return None

        from runweld.engine.supervisor import retire_on_prelaunch_error

        with retire_on_prelaunch_error(attempt["id"]):
            isolated_cwd.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                isolated_cwd.chmod(0o700)
            logs_dir = task_ref.task_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / f"attempt-{attempt['id']}.log"
            with db.transaction() as conn:
                conn.execute("UPDATE task_attempts SET log_path = ? WHERE id = ?", (str(log_path), attempt["id"]))
            log_handle = log_path.open("a", encoding="utf-8")

        def on_confirmed(att_id: int = int(attempt["id"])) -> None:
            _mark_report_running(task_ref, generation_id, att_id, forbidden_roots=forbidden_roots, secrets=secrets)

        def on_spawn(pid: int, pgid: int, att_id: int = int(attempt["id"])) -> None:
            db.update_attempt_process(att_id, worker_pid=pid, worker_pgid=pgid)

        req.on_spawn = on_spawn

        def on_event(ev: RunEvent, _log_handle: Any = log_handle) -> None:
            line = ""
            if ev.kind == "text":
                line = ev.text if ev.delta else (ev.text + "\n")
            elif ev.kind == "error":
                line = f"[error] {ev.text}\n"
            elif ev.kind == "status" and ev.text:
                line = f"{ev.text}\n"
            if line:
                _log_handle.write(line)
                _log_handle.flush()

        from runweld.engine.supervisor import DaemonPaused, defer_unstarted_dispatch
        from runweld.engine.task_terminal import append_task_timeline
        from runweld.engine.terminal_ui import format_worker_title
        from runweld.engine.worker import cleanup_applied_worker

        reporter_title = format_worker_title(
            "reporter", subkey, attempt["model"], attempt["effort"],
        )
        append_task_timeline(
            task_ref,
            {
                "kind": "worker.started",
                "attempt_id": int(attempt["id"]),
                "stage": "finish",
                "role": "reporter",
                "subkey": subkey,
                "provider": attempt["provider"],
                "model": attempt["model"],
                "effort": attempt["effort"],
                "title": reporter_title,
                "msg": f"Running {reporter_title}",
            },
        )

        try:
            res: RunResult = await run_worker(
                task_ref,
                attempt,
                req,
                on_event,
                on_confirmed=on_confirmed,
                extra_payload=extra_payload,
            )
            resource_slots.release(attempt["id"])
        except DaemonPaused:
            defer_unstarted_dispatch(int(attempt["id"]))
            if outcome_state is not None:
                outcome_state["paused"] = True
            return None
        except RunweldError as exc:
            resource_slots.release(attempt["id"], unlaunched=True)
            db.finish_attempt(
                int(attempt["id"]),
                status="failed",
                error=str(exc.message),
                recover_stopped=recover_stopped,
            )
            append_task_timeline(
                task_ref,
                {
                    "kind": "worker.finished",
                    "attempt_id": int(attempt["id"]),
                    "stage": "finish",
                    "role": "reporter",
                    "subkey": subkey,
                    "status": "failed",
                    "error": str(exc.message),
                    "msg": f"{subkey} failed",
                },
            )
            return _fail_report(
                task_ref,
                generation_id,
                str(exc.message),
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                attempt_id=int(attempt["id"]),
            )
        finally:
            log_handle.close()

        if not res.ok:
            final_att_status = "stopped" if res.stopped else "failed"
            db.finish_attempt(
                int(attempt["id"]),
                status=final_att_status,
                input_tokens=res.usage.input_tokens,
                output_tokens=res.usage.output_tokens,
                cached_tokens=res.usage.cached_tokens,
                error=res.error or f"reporter {final_att_status}",
                recover_stopped=recover_stopped,
            )
            append_task_timeline(
                task_ref,
                {
                    "kind": "worker.finished",
                    "attempt_id": int(attempt["id"]),
                    "stage": "finish",
                    "role": "reporter",
                    "subkey": subkey,
                    "status": final_att_status,
                    "error": res.error or f"reporter {final_att_status}",
                    "msg": f"{subkey} {final_att_status}",
                },
            )
            return _fail_report(
                task_ref,
                generation_id,
                res.error or f"Reporter provider {final_att_status}",
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                attempt_id=int(attempt["id"]),
            )

        narrative = extract_json_object(res.text)
        self_check = _read_self_check(task_ref, int(attempt["id"]))
        if narrative is None:
            val_errors = ["reporter response did not contain a valid JSON object"]
        else:
            cur_meta = db.get_final_report_meta(task_ref.pk) or rec
            val_errors = _validate_candidate_narrative(
                task_ref,
                st,
                narrative=narrative,
                recorded_facts=recorded_facts,
                candidates=candidates,
                revision=int(cur_meta["revision"]) + 1,
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                self_check=self_check,
            )

        if val_errors:
            err_summary = "; ".join(val_errors[:5])
            db.finish_attempt(
                int(attempt["id"]),
                status="failed",
                input_tokens=res.usage.input_tokens,
                output_tokens=res.usage.output_tokens,
                cached_tokens=res.usage.cached_tokens,
                error=err_summary,
                result_json={"text": res.text, "repair_errors": val_errors},
                recover_stopped=recover_stopped,
            )
            append_task_timeline(
                task_ref,
                {
                    "kind": "worker.finished",
                    "attempt_id": int(attempt["id"]),
                    "stage": "finish",
                    "role": "reporter",
                    "subkey": subkey,
                    "status": "failed",
                    "error": err_summary,
                    "msg": f"{subkey} failed",
                },
            )
            if turn < _MAX_REPAIR_TURNS:
                repair_errors = val_errors
                previous_text = res.text
                repair_of = int(attempt["id"])
                continue
            return _fail_report(
                task_ref,
                generation_id,
                f"Final report validation failed after correction: {err_summary}",
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                attempt_id=int(attempt["id"]),
            )

        assert isinstance(narrative, dict)
        db.finish_attempt(
            int(attempt["id"]),
            status="done",
            input_tokens=res.usage.input_tokens,
            output_tokens=res.usage.output_tokens,
            cached_tokens=res.usage.cached_tokens,
            summary="Validated final report narrative",
            result_json={"narrative": narrative},
            result_head=generation_id,
            recover_stopped=recover_stopped,
        )
        append_task_timeline(
            task_ref,
            {
                "kind": "worker.finished",
                "attempt_id": int(attempt["id"]),
                "stage": "finish",
                "role": "reporter",
                "subkey": subkey,
                "status": "done",
                "summary": "Validated final report narrative",
                "msg": f"{subkey} done",
            },
        )
        published = _publish_validated_result(
            task_ref,
            generation_id,
            int(attempt["id"]),
            narrative,
            candidates=candidates,
            forbidden_roots=forbidden_roots,
            secrets=secrets,
        )
        with suppress(Exception):
            cleanup_applied_worker(task_ref, int(attempt["id"]))
        return published

    return None


def drive_final_report(
    task_ref: TaskRef,
    generation_id: str,
    *,
    runner_bins: dict[str, str] | None = None,
    hc_bin: str | None = None,
) -> dict[str, Any] | None:
    """Synchronous entry point for one report generation driver process."""
    try:
        with _report_lock(task_ref):
            outcome_state: dict[str, Any] = {"paused": False}
            res: dict[str, Any] | None = None
            err_msg = ""
            try:
                res = asyncio.run(
                    _drive_final_report_async(
                        task_ref,
                        generation_id,
                        runner_bins=runner_bins,
                        hc_bin=hc_bin,
                        outcome_state=outcome_state,
                    )
                )
                return res
            except Exception as exc:
                err_msg = str(exc) or type(exc).__name__
                raise
            finally:
                if not outcome_state.get("paused"):
                    with suppress(Exception):
                        from runweld.engine.task_terminal import close_task_terminal

                        if err_msg:
                            close_task_terminal(
                                task_ref,
                                hc_bin=hc_bin,
                                final_state="error",
                                final_msg=err_msg,
                            )
                        elif isinstance(res, dict) and res.get("status") == "ready":
                            close_task_terminal(
                                task_ref,
                                hc_bin=hc_bin,
                                final_state="done",
                                final_msg="Final report complete",
                            )
                        elif isinstance(res, dict) and res.get("status") == "failed":
                            close_task_terminal(
                                task_ref,
                                hc_bin=hc_bin,
                                final_state="error",
                                final_msg=str(res.get("error") or "Final report failed"),
                            )
    except BlockingIOError:
        return None
