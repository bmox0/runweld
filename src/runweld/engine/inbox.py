"""Non-blocking HTTPS Runweld Inbox v1 publisher, probe, sync, and status engine (Layer 3)."""

from __future__ import annotations

import datetime
import email.utils
import http.client
import json
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from runweld.core.final_report import FINAL_REPORT_FILENAME, sanitize_text
from runweld.core.inbox import (
    INBOX_CONTRACT_VERSION,
    INBOX_HEADER_CONTRACT_VERSION,
    INBOX_HEADER_DELIVERY_ID,
    INBOX_LOOPBACK_HOSTS,
    build_final_report_envelope,
    build_letter_id,
    build_session_payload,
    clear_host_inbox_config,
    encode_letter_id_segment,
    is_host_inbox_enabled,
    read_host_inbox_config,
    redact_inbox_secret,
    validate_host_id,
    validate_host_label,
    validate_inbox_url,
    write_host_inbox_config,
)
from runweld.core.io import read_direct_bytes, sha256_text
from runweld.core.models import FactoryRef, ProjectRef, TaskRef, state_dir
from runweld.core.phase_graph import phase_dependencies
from runweld.core.schema import effective_task_title, utc_now
from runweld.engine.status import classify_task_status, last_worker_result, queue_lines
from runweld.errors import RunweldError
from runweld.factory.config import (
    env_value_is_secret,
    read_factory_inbox_secret,
    read_local_secrets,
    resolve_effective_inbox_policy,
)
from runweld.state import db
from runweld.state.repos.resource_slots import slot_snapshot
from runweld.workflow.final_report import task_forbidden_roots

DEFAULT_TIMEOUT_SECONDS = 8.0
_INITIAL_BACKOFF_SECONDS = 5
_MAX_BACKOFF_SECONDS = 300
_MAX_RETRY_AFTER_SECONDS = 3600
_MAX_RESPONSE_BODY_BYTES = 4096
_USER_AGENT = f"runweld-inbox-publisher/{INBOX_CONTRACT_VERSION}"

_TRANSIENT_HTTP_STATUSES = frozenset({408, 429})
_AUTH_PAUSE_HTTP_STATUSES = frozenset({401, 403})

_CATALOG_SYNC_LOCK = threading.Lock()
_LAST_SYNCED_CATALOG_BY_HOST: dict[tuple[str, str, str], str] = {}


def _default_host_label() -> str:
    try:
        raw = socket.gethostname()
    except OSError:
        raw = ""
    cleaned = re.sub(r"[\r\n\0\t]+", " ", str(raw or "")).strip()
    if cleaned.lower().endswith(".local"):
        cleaned = cleaned[:-6].strip()
    cleaned = cleaned[:128].strip()
    return cleaned or "Runweld Mac"


def _extract_remote_error(body_text: str, fallback: str) -> str:
    if body_text:
        try:
            parsed = json.loads(body_text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("code")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()
            elif isinstance(err, str) and err.strip():
                msg = parsed.get("message")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()
                return err.strip()
            msg = parsed.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
    return fallback


def build_host_factories_catalog(*, db_file: Path | None = None) -> list[dict[str, Any]]:
    """Build the secret-free, path-free sorted factory/project catalog for host registration."""
    factories = db.list_factories(db_file=db_file)
    projects = db.list_projects(db_file=db_file)
    projects_by_factory: dict[str, list[str]] = {}
    for proj in projects:
        projects_by_factory.setdefault(proj.factory.name, []).append(proj.slug)
    catalog: list[dict[str, Any]] = []
    for fac in sorted(factories, key=lambda f: f.name):
        slugs = sorted(set(projects_by_factory.get(fac.name, [])))
        catalog.append({"name": fac.name, "projects": slugs})
    return catalog


def _catalog_fingerprint(host_id: str, host_label: str, catalog: list[dict[str, Any]]) -> str:
    return sha256_text(
        json.dumps(
            {"host_id": host_id, "label": host_label, "factories": catalog},
            sort_keys=True,
            ensure_ascii=False,
        )
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects so bearer credentials never cross origins."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _parse_iso_utc(value: str | None) -> datetime.datetime:
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(text)
            if dt.tzinfo is not None:
                return dt.astimezone(datetime.timezone.utc)
        except ValueError:
            pass
    return datetime.datetime.now(datetime.timezone.utc)


def _format_iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_retry_after(header_value: str | None, *, now_dt: datetime.datetime) -> int | None:
    if not isinstance(header_value, str) or not header_value.strip():
        return None
    raw = header_value.strip()
    if raw.isdigit():
        return max(1, min(_MAX_RETRY_AFTER_SECONDS, int(raw)))
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        delta = int((dt.astimezone(datetime.timezone.utc) - now_dt).total_seconds())
        return max(1, min(_MAX_RETRY_AFTER_SECONDS, delta))
    except (TypeError, ValueError, OverflowError):
        return None


def _compute_next_attempt_at(
    *,
    attempts: int,
    now_iso: str,
    retry_after_header: str | None = None,
) -> str:
    now_dt = _parse_iso_utc(now_iso)
    base_delay = min(_MAX_BACKOFF_SECONDS, _INITIAL_BACKOFF_SECONDS * (2 ** min(max(0, attempts), 10)))
    retry_after = _parse_retry_after(retry_after_header, now_dt=now_dt)
    delay = min(_MAX_RETRY_AFTER_SECONDS, max(base_delay, retry_after)) if retry_after is not None else base_delay
    return _format_iso_utc(now_dt + datetime.timedelta(seconds=delay))


def _sanitize_diag(
    text: Any,
    *,
    secrets: list[str] | tuple[str, ...] = (),
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
) -> str:
    cleaned = redact_inbox_secret(text, *secrets)
    if forbidden_roots:
        cleaned = sanitize_text(cleaned, forbidden_roots=forbidden_roots)
    return cleaned.strip()


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if host in INBOX_LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _read_bounded_body(fp: Any) -> str:
    if fp is None:
        return ""
    try:
        raw = fp.read(_MAX_RESPONSE_BODY_BYTES)
    except Exception:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return str(raw).strip()


def _http_request(
    *,
    method: str,
    url: str,
    token: str | None,
    delivery_id: str,
    payload_bytes: bytes | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute a single redirect-free HTTP/HTTPS request and return a classified result dict."""
    headers = {
        INBOX_HEADER_CONTRACT_VERSION: str(INBOX_CONTRACT_VERSION),
        INBOX_HEADER_DELIVERY_ID: delivery_id,
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload_bytes is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=payload_bytes, headers=headers, method=method)
    opener = _build_opener(url)
    t0 = time.monotonic()

    try:
        with opener.open(req, timeout=max(0.5, float(timeout_seconds))) as resp:
            status = int(getattr(resp, "status", resp.getcode()))
            body_text = _read_bounded_body(resp)
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            return {
                "ok": 200 <= status < 300,
                "status": status,
                "retry_after": resp.headers.get("Retry-After") if resp.headers else None,
                "body": body_text,
                "error_code": "" if 200 <= status < 300 else f"http_{status}",
                "error": "" if 200 <= status < 300 else f"HTTP {status}",
                "latency_ms": latency_ms,
            }
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        snippet = _read_bounded_body(exc)
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if 300 <= status < 400:
            return {
                "ok": False,
                "status": status,
                "retry_after": None,
                "body": "",
                "error_code": "redirect_blocked",
                "error": f"HTTP {status} redirect refused by Inbox transport policy",
                "latency_ms": latency_ms,
            }
        detail = f"HTTP {status}" + (f": {snippet[:200]}" if snippet else "")
        return {
            "ok": False,
            "status": status,
            "retry_after": retry_after,
            "body": snippet,
            "error_code": f"http_{status}",
            "error": detail,
            "latency_ms": latency_ms,
        }
    except (TimeoutError, socket.timeout) as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "status": None,
            "retry_after": None,
            "body": "",
            "error_code": "timeout",
            "error": f"Request timed out after {timeout_seconds:.1f}s ({exc})",
            "latency_ms": latency_ms,
        }
    except urllib.error.URLError as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        reason = exc.reason
        is_timeout = isinstance(reason, (TimeoutError, socket.timeout))
        return {
            "ok": False,
            "status": None,
            "retry_after": None,
            "body": "",
            "error_code": "timeout" if is_timeout else "network_error",
            "error": f"Inbox transport error: {reason}",
            "latency_ms": latency_ms,
        }
    except (http.client.HTTPException, OSError) as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "status": None,
            "retry_after": None,
            "body": "",
            "error_code": "network_error",
            "error": f"Inbox transport error: {exc}",
            "latency_ms": latency_ms,
        }


def _collect_task_secrets(task_ref: TaskRef, token: str) -> list[str]:
    secrets_list = [token]
    local_sec = read_local_secrets(task_ref.project)
    for name in ("env", "accounts"):
        section = local_sec.get(name)
        if not isinstance(section, dict):
            continue
        for key, raw_value in section.items():
            text = str(raw_value)
            value = text.strip()
            if not value or (name == "env" and not env_value_is_secret(key, value, local=True)):
                continue
            secrets_list.append(value)
            if name == "accounts" and " / " in text:
                secrets_list.extend(part.strip() for part in text.split(" / ", 1) if part.strip())
    return secrets_list


def _build_session_progress(st: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    raw_phases = plan.get("phases")
    dependencies, _ = phase_dependencies(raw_phases, id_key="n")
    phases = [p for p in raw_phases if isinstance(p, dict)] if isinstance(raw_phases, list) else []
    phases_done = sum(1 for p in phases if p.get("status") == "done")
    current_phase = None
    for p in phases:
        if p.get("status") != "done":
            try:
                number = int(p.get("n") or 0)
            except (TypeError, ValueError, OverflowError):
                number = 0
            current_phase = {
                "n": number,
                "title": str(p.get("title") or ""),
                "status": str(p.get("status") or "waiting"),
            }
            break
    review_obj = st.get("review") if isinstance(st.get("review"), dict) else {}
    cycles = review_obj.get("cycles") if isinstance(review_obj.get("cycles"), list) else []
    rounds = st.get("rounds") if isinstance(st.get("rounds"), list) else []
    run_attempts = [a for a in attempts if str(a.get("role") or "").strip().lower() != "reporter"]
    progress: dict[str, Any] = {
        "phases_total": len(phases),
        "phases_done": phases_done,
        "current_phase": current_phase,
        "review_cycles": len(cycles),
        "rounds": len(rounds),
        "attempts": len(run_attempts),
    }
    if dependencies is not None:
        progress["phases"] = [
            {
                "id": p["n"],
                "title": str(p.get("title") or ""),
                "status": str(p.get("status") or "waiting"),
                "waits": dependencies[p["n"]],
            }
            for p in phases
        ]
    return progress


def _build_session_questions(
    st: dict[str, Any],
    disp: dict[str, Any],
    last_worker: dict[str, Any] | None,
) -> list[str]:
    out: list[str] = []
    blocker = st.get("build_blocker")
    if isinstance(blocker, dict):
        q = blocker.get("question")
        if isinstance(q, str) and q.strip():
            out.append(q.strip())
    if disp.get("state") == "waiting" and isinstance(last_worker, dict):
        if isinstance(last_worker.get("questions"), list):
            for q in last_worker["questions"]:
                if isinstance(q, str) and q.strip() and q.strip() not in out:
                    out.append(q.strip())
        q_single = last_worker.get("question")
        if isinstance(q_single, str) and q_single.strip() and q_single.strip() not in out:
            out.append(q_single.strip())
    return out


def _build_session_summary(
    st: dict[str, Any],
    disp: dict[str, Any],
    last_worker: dict[str, Any] | None,
) -> str | None:
    outcome_obj = st.get("outcome") if isinstance(st.get("outcome"), dict) else None
    if outcome_obj and isinstance(outcome_obj.get("reason"), str) and outcome_obj["reason"].strip():
        return outcome_obj["reason"].strip()
    if isinstance(last_worker, dict):
        for key in ("summary", "settled", "became", "reply"):
            val = last_worker.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    reason = disp.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return None


def _build_session_integration(st: dict[str, Any]) -> dict[str, Any]:
    fin = st.get("finish") if isinstance(st.get("finish"), dict) else {}
    fin_cfg = ((st.get("run") or {}).get("finish") or {}) if isinstance(st.get("run"), dict) else {}
    outcome_obj = st.get("outcome") if isinstance(st.get("outcome"), dict) else {}
    status = str(st.get("status") or "active")
    req_url = fin.get("request_url")
    req_url_clean = (
        req_url.strip()
        if isinstance(req_url, str) and req_url.strip().startswith(("http://", "https://"))
        else None
    )
    return {
        "branch": st.get("branch") if isinstance(st.get("branch"), str) and st["branch"].strip() else None,
        "target": str(fin_cfg.get("target") or "main"),
        "mode": str(fin_cfg.get("how") or "ff-only"),
        "outcome": str(outcome_obj.get("kind") or (status if status != "active" else "") or "") or None,
        "merged_commit": fin.get("merged_commit") if isinstance(fin.get("merged_commit"), str) else None,
        "merged_at": fin.get("merged_at") if isinstance(fin.get("merged_at"), str) else None,
        "request_url": req_url_clean,
        "cleanup_pending": [str(p).strip() for p in (fin.get("cleanup_pending") or []) if str(p).strip()],
    }


def _build_session_stats(st: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    run_attempts = [a for a in attempts if str(a.get("role") or "").strip().lower() != "reporter"]
    in_tok = 0
    cached_tok = 0
    out_tok = 0
    models: list[str] = []
    for att in run_attempts:
        in_tok += max(0, int(att.get("input_tokens") or 0))
        cached_tok += max(0, int(att.get("cached_tokens") or 0))
        out_tok += max(0, int(att.get("output_tokens") or 0))
        parts = [str(p).strip() for p in (att.get("provider"), att.get("model"), att.get("effort")) if p and str(p).strip()]
        if parts:
            label = " / ".join(parts)
            if label not in models:
                models.append(label)
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    phases = plan.get("phases")
    review_obj = st.get("review") if isinstance(st.get("review"), dict) else {}
    return {
        "tokens": {
            "input": in_tok,
            "cached": cached_tok,
            "output": out_tok,
            "total": in_tok + out_tok,
        },
        "counts": {
            "phases": len(phases) if isinstance(phases, list) else 0,
            "cycles": len(review_obj.get("cycles") or []),
            "rounds": len(st.get("rounds") or []),
            "attempts": len(run_attempts),
        },
        "models": models,
    }


def _assemble_session_for_delivery(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    policy: dict[str, Any],
    seq: int,
    secrets: list[str],
    now_iso: str,
    db_file: Path | None = None,
) -> dict[str, Any]:
    attempts = db.list_attempts(task_ref.pk, db_file=db_file)
    slots = slot_snapshot(db_file=db_file)
    disp = classify_task_status(task_ref, st, attempts=attempts, direct=True, slots=slots)
    last_worker = last_worker_result(task_ref, attempts)
    queued = disp["state"] == "queued"
    queue_text = "\n".join(queue_lines(disp["queue"], slots))
    reason = str(disp.get("reason") or "").strip()
    summary = _build_session_summary(st, disp, last_worker)
    if queue_text:
        if queued:
            reason = queue_text
        elif disp["state"] == "running":
            reason = "\n".join(filter(None, (reason, queue_text)))
        summary = queue_text if queued else "\n".join(filter(None, (queue_text, summary)))
    ts_map = db.task_activity_timestamps([task_ref.pk], db_file=db_file)
    ts_info = ts_map.get(task_ref.pk) or {}
    fr_meta = db.get_final_report_meta(task_ref.pk, db_file=db_file)
    forbidden_roots = task_forbidden_roots(task_ref, st)

    created_at = ts_info.get("created_at") or str(st.get("created_at") or now_iso)
    updated_at = ts_info.get("updated_at") or now_iso
    last_activity_at = ts_info.get("last_activity_at") or updated_at

    return build_session_payload(
        factory=task_ref.project.factory.name,
        project=task_ref.project.key,
        task_id=task_ref.task_id,
        folder=task_ref.folder,
        recipient=str(policy["recipient"]),
        host_id=policy.get("host_id"),
        seq=seq,
        status=str(st.get("status") or "active"),
        stage=str(st.get("stage") or "clarify"),
        display_state="idle" if queued else str(disp["state"]),
        created_at=created_at,
        updated_at=updated_at,
        last_activity_at=last_activity_at,
        final_report_status=str(fr_meta["status"]) if fr_meta and fr_meta.get("status") else None,
        final_report_revision=int(fr_meta["revision"]) if fr_meta and fr_meta.get("revision") else None,
        sent_at=now_iso,
        checkpoint=disp.get("checkpoint"),
        outcome=disp.get("outcome"),
        selected_fields=policy["fields"],
        title=effective_task_title(st),
        goal=str(st.get("goal") or "").strip() or None,
        reason=reason or None,
        progress=_build_session_progress(st, attempts),
        questions=_build_session_questions(st, disp, last_worker),
        summary=summary,
        integration=_build_session_integration(st),
        stats=_build_session_stats(st, attempts),
        forbidden_roots=forbidden_roots,
        secrets=secrets,
    )


def _assemble_final_report_for_delivery(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    policy: dict[str, Any],
    seq: int,
    secrets: list[str],
    now_iso: str,
    db_file: Path | None = None,
) -> dict[str, Any]:
    report = db.get_final_report_record(task_ref.pk, db_file=db_file)
    if report is None or report["status"] != "ready":
        raise RunweldError(
            "final-report-not-ready",
            f"Final Report for {task_ref.full_id} is not ready (status: {(report or {}).get('status')!r})",
        )
    report_path = task_ref.task_dir / FINAL_REPORT_FILENAME
    if report_path.is_symlink() or not report_path.is_file():
        raise RunweldError(
            "final-report-missing",
            f"Final Report artifact is missing for {task_ref.full_id}",
        )
    try:
        doc = json.loads(read_direct_bytes(report_path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RunweldError) as exc:
        raise RunweldError("final-report-unreadable", f"Could not read Final Report JSON: {exc}") from None

    forbidden_roots = task_forbidden_roots(task_ref, st)
    return build_final_report_envelope(
        factory=task_ref.project.factory.name,
        project=task_ref.project.key,
        task_id=task_ref.task_id,
        folder=task_ref.folder,
        recipient=str(policy["recipient"]),
        host_id=policy.get("host_id"),
        seq=seq,
        final_report=doc,
        expected_facts=report["recorded_facts"] or None,
        attachments=str(policy["attachments"]),
        sent_at=now_iso,
        forbidden_roots=forbidden_roots,
        secrets=secrets,
    )


def _resolve_task_for_outbox_item(
    item: dict[str, Any],
    *,
    db_file: Path | None = None,
) -> tuple[TaskRef, dict[str, Any]] | None:
    proj = db.get_project_by_key(str(item["factory"]), str(item["project_slug"]), db_file=db_file)
    if proj is None:
        return None
    pair = db.get_task(proj.id, str(item["task_id"]), db_file=db_file)
    if pair is None or pair[0].pk != int(item["task_pk"]):
        return None
    return pair


def _deliver_outbox_item(
    item: dict[str, Any],
    *,
    timeout_seconds: float,
    now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    start_iso = now or utc_now()
    task_pk = int(item["task_pk"])
    kind = str(item["kind"])
    seq = int(item["seq"])
    attempts = int(item["attempts"])

    base_res = {
        "task_pk": task_pk,
        "factory": str(item["factory"]),
        "project": str(item["project"]),
        "task_id": str(item["task_id"]),
        "kind": kind,
        "seq": seq,
        "http_status": None,
        "error_code": "",
        "error": "",
    }

    pair = _resolve_task_for_outbox_item(item, db_file=db_file)
    if pair is None:
        db.record_inbox_delivery_failure(
            task_pk,
            kind,
            error_code="task_missing",
            error="Task record no longer exists",
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "failed", "error_code": "task_missing", "error": "Task record no longer exists"}

    task_ref, st = pair
    forbidden_roots = task_forbidden_roots(task_ref, st)

    try:
        policy = resolve_effective_inbox_policy(task_ref.project.factory, task_ref.project)
    except RunweldError as exc:
        msg = _sanitize_diag(exc.message, forbidden_roots=forbidden_roots)
        db.record_inbox_delivery_failure(
            task_pk,
            kind,
            error_code="bad_inbox_config",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "failed", "error_code": "bad_inbox_config", "error": msg}

    if not policy["enabled"] or not policy.get("url") or not policy.get("recipient"):
        msg = f"Inbox publication is disabled for {task_ref.project.key}"
        db.record_inbox_delivery_paused(
            task_pk,
            kind,
            error_code="inbox_disabled",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "paused", "error_code": "inbox_disabled", "error": msg}

    try:
        base_url = validate_inbox_url(policy["url"])
    except RunweldError as exc:
        msg = _sanitize_diag(exc.message, forbidden_roots=forbidden_roots)
        db.record_inbox_delivery_failure(
            task_pk,
            kind,
            error_code="bad_inbox_url",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "failed", "error_code": "bad_inbox_url", "error": msg}

    host_id: str | None = policy.get("host_id") if policy.get("mode") == "host" else None
    try:
        if policy.get("mode") == "host":
            host_cfg = read_host_inbox_config(strict=True)
            token = host_cfg["bearer_token"] if host_cfg else None
        else:
            token = read_factory_inbox_secret(task_ref.project.factory)
    except RunweldError as exc:
        msg = _sanitize_diag(exc.message, forbidden_roots=forbidden_roots)
        db.record_inbox_delivery_paused(
            task_pk,
            kind,
            error_code="bad_token",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "paused", "error_code": "bad_token", "error": msg}

    if not token:
        msg = (
            "Local host Inbox bearer token is missing"
            if policy.get("mode") == "host"
            else f"Local Inbox bearer token is missing for factory `{task_ref.project.factory.name}`"
        )
        db.record_inbox_delivery_paused(
            task_pk,
            kind,
            error_code="missing_token",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "paused", "error_code": "missing_token", "error": msg}

    try:
        secrets = _collect_task_secrets(task_ref, token)
    except (OSError, RunweldError, ValueError):
        msg = "Cannot read project local secrets. Fix the local secrets file and retry Inbox sync."
        db.record_inbox_delivery_paused(
            task_pk,
            kind,
            error_code="bad_local_secrets",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "paused", "error_code": "bad_local_secrets", "error": msg}

    try:
        if kind == "session":
            payload = _assemble_session_for_delivery(
                task_ref,
                st,
                policy=policy,
                seq=seq,
                secrets=secrets,
                now_iso=start_iso,
                db_file=db_file,
            )
            endpoint_suffix = "session"
        else:
            payload = _assemble_final_report_for_delivery(
                task_ref,
                st,
                policy=policy,
                seq=seq,
                secrets=secrets,
                now_iso=start_iso,
                db_file=db_file,
            )
            endpoint_suffix = "final-report"
    except RunweldError as exc:
        msg = _sanitize_diag(exc.message, secrets=secrets, forbidden_roots=forbidden_roots)
        db.record_inbox_delivery_failure(
            task_pk,
            kind,
            error_code=exc.code or "invalid_payload",
            error=msg,
            attempted_seq=seq,
            now=start_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "failed", "error_code": exc.code or "invalid_payload", "error": msg}

    letter_id = build_letter_id(
        task_ref.project.factory.name,
        task_ref.project.slug,
        task_ref.folder,
        host_id=host_id,
    )
    encoded_lid = encode_letter_id_segment(letter_id)
    target_url = f"{base_url}/v1/ingest/tasks/{encoded_lid}/{endpoint_suffix}"
    delivery_id = uuid.uuid4().hex
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    resp = _http_request(
        method="PUT",
        url=target_url,
        token=token,
        delivery_id=delivery_id,
        payload_bytes=payload_bytes,
        timeout_seconds=timeout_seconds,
    )
    done_iso = now or utc_now()

    http_status = resp["status"]
    safe_err = _sanitize_diag(resp["error"], secrets=(token,), forbidden_roots=forbidden_roots)

    if resp["ok"]:
        notify_key = str(payload.get("notify_key") or "")
        db.record_inbox_delivery_success(
            task_pk,
            kind,
            delivered_seq=seq,
            http_status=int(http_status or 200),
            notify_key=notify_key,
            now=done_iso,
            db_file=db_file,
        )
        return {**base_res, "outcome": "delivered", "http_status": http_status, "notify_key": notify_key}

    if http_status in _AUTH_PAUSE_HTTP_STATUSES:
        db.record_inbox_delivery_paused(
            task_pk,
            kind,
            error_code=resp["error_code"],
            error=safe_err,
            http_status=http_status,
            attempted_seq=seq,
            now=done_iso,
            db_file=db_file,
        )
        return {
            **base_res,
            "outcome": "paused",
            "http_status": http_status,
            "error_code": resp["error_code"],
            "error": safe_err,
        }

    is_transient = (
        http_status is None
        or http_status in _TRANSIENT_HTTP_STATUSES
        or (500 <= http_status <= 599)
    )
    if is_transient:
        next_at = _compute_next_attempt_at(
            attempts=attempts,
            now_iso=done_iso,
            retry_after_header=resp.get("retry_after"),
        )
        db.record_inbox_delivery_retry(
            task_pk,
            kind,
            error_code=resp["error_code"],
            error=safe_err,
            next_attempt_at=next_at,
            http_status=http_status,
            now=done_iso,
            db_file=db_file,
        )
        return {
            **base_res,
            "outcome": "retried",
            "http_status": http_status,
            "error_code": resp["error_code"],
            "error": safe_err,
            "next_attempt_at": next_at,
        }

    db.record_inbox_delivery_failure(
        task_pk,
        kind,
        error_code=resp["error_code"],
        error=safe_err,
        http_status=http_status,
        attempted_seq=seq,
        now=done_iso,
        db_file=db_file,
    )
    return {
        **base_res,
        "outcome": "failed",
        "http_status": http_status,
        "error_code": resp["error_code"],
        "error": safe_err,
    }


def flush_inbox_outbox(
    *,
    limit: int = 20,
    factory_name: str | None = None,
    project_id: int | None = None,
    task_pk: int | None = None,
    kind: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    now: str | None = None,
    claim_now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Claim and deliver due SQLite `inbox_outbox` items with bounded timeouts and backoff."""
    lease_now = now or utc_now()
    due_cutoff = claim_now or lease_now
    per_item_budget = max(1, int(timeout_seconds) + 1) + 2
    lease_seconds = max(30, per_item_budget * max(1, int(limit)) + 20)
    claimed = db.claim_due_inbox_items(
        limit=limit,
        now=lease_now,
        due_before=due_cutoff,
        lease_seconds=lease_seconds,
        factory_name=factory_name,
        project_id=project_id,
        task_pk=task_pk,
        kind=kind,
        db_file=db_file,
    )

    counts = {"delivered": 0, "retried": 0, "paused": 0, "failed": 0}
    results: list[dict[str, Any]] = []
    for item in claimed:
        res = _deliver_outbox_item(
            item,
            timeout_seconds=timeout_seconds,
            now=now,
            db_file=db_file,
        )
        outcome = str(res.get("outcome") or "failed")
        if outcome in counts:
            counts[outcome] += 1
        results.append(res)

    return {
        "claimed": len(claimed),
        **counts,
        "results": results,
    }


def connect_inbox_host(
    *,
    url: str,
    code: str,
    label: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Pair this Mac with a Runweld Inbox server using a one-time Server Connect Code."""
    base_url = validate_inbox_url(url)
    if not isinstance(code, str) or not code.strip() or "\n" in code or "\r" in code or "\0" in code:
        raise RunweldError(
            "bad-connect-code",
            "Server Connect Code must be a non-empty single-line string",
            "generate a fresh 6-digit code with `runweld-inbox host code` and retry",
        )
    clean_code = code.strip()
    if label is not None and str(label).strip():
        host_label = validate_host_label(label)
    else:
        host_label = _default_host_label()

    catalog = build_host_factories_catalog(db_file=db_file)
    body_obj = {
        "code": clean_code,
        "label": host_label,
        "factories": catalog,
    }
    payload_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    delivery_id = uuid.uuid4().hex
    endpoint = f"{base_url}/v1/hosts/pair"

    resp = _http_request(
        method="POST",
        url=endpoint,
        token=None,
        delivery_id=delivery_id,
        payload_bytes=payload_bytes,
        timeout_seconds=timeout_seconds,
    )
    if not resp["ok"]:
        remote_msg = _extract_remote_error(resp.get("body", ""), resp.get("error") or "Host pairing failed")
        safe_msg = _sanitize_diag(remote_msg, secrets=(clean_code,))
        raise RunweldError(
            "inbox-connect-failed",
            f"Could not connect to Runweld Inbox: {safe_msg}",
            "verify the server URL and generate a fresh 6-digit code with `runweld-inbox host code`",
        )

    try:
        parsed = json.loads(resp.get("body") or "{}")
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or parsed.get("ok") is False:
        err_msg = _extract_remote_error(resp.get("body", ""), "Invalid pairing response from Inbox server")
        safe_msg = _sanitize_diag(err_msg, secrets=(clean_code,))
        raise RunweldError(
            "inbox-connect-failed",
            f"Could not connect to Runweld Inbox: {safe_msg}",
            "verify the Inbox server version and retry with a fresh code",
        )

    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    raw_host_id = data.get("host_id")
    raw_token = data.get("token") or data.get("bearer_token")
    raw_label = data.get("label") or host_label

    try:
        host_id = validate_host_id(raw_host_id)
        resolved_label = validate_host_label(raw_label)
    except RunweldError as exc:
        raise RunweldError(
            "inbox-connect-failed",
            f"Invalid host pairing metadata from Inbox server: {exc.message}",
            "verify the Inbox server implements the host pairing v1 contract",
        ) from None

    if not isinstance(raw_token, str) or not raw_token.strip() or "\n" in raw_token or "\r" in raw_token or "\0" in raw_token:
        raise RunweldError(
            "inbox-connect-failed",
            "Inbox server pairing response did not include a valid host bearer token",
            "verify the Inbox server implements `/v1/hosts/pair`",
        )
    host_token = raw_token.strip()
    connected_at = utc_now()

    write_host_inbox_config(
        url=base_url,
        host_id=host_id,
        host_label=resolved_label,
        bearer_token=host_token,
        connected_at=connected_at,
        enabled=True,
    )

    cache_key = (str(state_dir()), base_url, host_id)
    with _CATALOG_SYNC_LOCK:
        _LAST_SYNCED_CATALOG_BY_HOST[cache_key] = _catalog_fingerprint(host_id, resolved_label, catalog)

    db.reset_inbox_outbox_backoff(include_paused=True, include_failed=False, db_file=db_file)

    enqueued_active = 0
    for tref, st in db.list_tasks(db_file=db_file):
        if str(st.get("status") or "active") != "active":
            continue
        policy = resolve_effective_inbox_policy(tref.project.factory, tref.project)
        if not policy["enabled"]:
            continue
        if db.enqueue_inbox_for_task(tref.pk, kind="session", db_file=db_file):
            enqueued_active += 1

    from runweld.engine.supervisor import wake_inbox_daemon

    wake_inbox_daemon()

    status = get_inbox_status(db_file=db_file)
    return {
        "ok": True,
        "connected": True,
        "url": base_url,
        "host_id": host_id,
        "host_label": resolved_label,
        "connected_at": connected_at,
        "enqueued_active_tasks": enqueued_active,
        **status,
    }


def sync_host_factories(
    *,
    force: bool = False,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Push the local factory/project catalog to `PUT /v1/hosts/factories` when host Inbox is active."""
    host_cfg = read_host_inbox_config(strict=False)
    if not host_cfg or not host_cfg.get("enabled"):
        return {"ok": False, "skipped": True, "synced": False, "reason": "not_connected"}

    base_url = host_cfg["url"]
    host_id = host_cfg["host_id"]
    host_label = host_cfg["host_label"]
    token = host_cfg["bearer_token"]
    catalog = build_host_factories_catalog(db_file=db_file)
    fp = _catalog_fingerprint(host_id, host_label, catalog)
    cache_key = (str(state_dir()), base_url, host_id)

    if not force:
        with _CATALOG_SYNC_LOCK:
            if _LAST_SYNCED_CATALOG_BY_HOST.get(cache_key) == fp:
                return {"ok": True, "synced": False, "unchanged": True, "factories": catalog}

    payload_bytes = json.dumps(
        {"label": host_label, "factories": catalog},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    delivery_id = uuid.uuid4().hex
    endpoint = f"{base_url}/v1/hosts/factories"
    resp = _http_request(
        method="PUT",
        url=endpoint,
        token=token,
        delivery_id=delivery_id,
        payload_bytes=payload_bytes,
        timeout_seconds=timeout_seconds,
    )
    if resp["ok"]:
        with _CATALOG_SYNC_LOCK:
            _LAST_SYNCED_CATALOG_BY_HOST[cache_key] = fp
        return {
            "ok": True,
            "synced": True,
            "http_status": resp["status"],
            "factories": catalog,
        }

    safe_err = _sanitize_diag(resp["error"], secrets=(token,))
    return {
        "ok": False,
        "synced": False,
        "http_status": resp["status"],
        "error_code": resp["error_code"],
        "error": safe_err,
        "factories": catalog,
    }


def disconnect_inbox_host(
    *,
    revoke_remote: bool = True,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Disconnect this Mac from Runweld Inbox (best-effort remote revocation + delete local/inbox.toml)."""
    host_cfg = read_host_inbox_config(strict=False)
    previous_host_id = host_cfg["host_id"] if host_cfg else None
    remote_revoked = False
    remote_error = ""

    if host_cfg and revoke_remote:
        token = host_cfg["bearer_token"]
        endpoint = f"{host_cfg['url']}/v1/hosts/disconnect"
        resp = _http_request(
            method="POST",
            url=endpoint,
            token=token,
            delivery_id=uuid.uuid4().hex,
            payload_bytes=b"{}",
            timeout_seconds=timeout_seconds,
        )
        if resp["ok"]:
            remote_revoked = True
        else:
            remote_error = _sanitize_diag(resp["error"], secrets=(token,))

    clear_host_inbox_config()

    cur_state = str(state_dir())
    with _CATALOG_SYNC_LOCK:
        for k in [key for key in _LAST_SYNCED_CATALOG_BY_HOST if key[0] == cur_state]:
            _LAST_SYNCED_CATALOG_BY_HOST.pop(k, None)

    result: dict[str, Any] = {
        "ok": True,
        "disconnected": True,
        "remote_revoked": remote_revoked,
        "previous_host_id": previous_host_id,
    }
    if remote_error:
        result["remote_error"] = remote_error
    return result


def probe_inbox_connection(
    factory: FactoryRef | None = None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run a read-only authenticated `GET /v1/ingest/ping` probe without mutating tasks."""
    if factory is None:
        try:
            host_cfg = read_host_inbox_config(strict=True)
        except RunweldError as exc:
            return {
                "ok": False,
                "mode": "host",
                "factory": None,
                "host_id": None,
                "host_label": None,
                "url": None,
                "endpoint": None,
                "http_status": None,
                "delivery_id": None,
                "latency_ms": 0,
                "token_present": False,
                "error_code": "bad_token",
                "error": _sanitize_diag(exc.message),
            }
        if not host_cfg or not host_cfg.get("enabled"):
            return {
                "ok": False,
                "mode": "none",
                "factory": None,
                "host_id": None,
                "host_label": None,
                "url": None,
                "endpoint": None,
                "http_status": None,
                "delivery_id": None,
                "latency_ms": 0,
                "token_present": False,
                "error_code": "not_configured",
                "error": "Host Inbox is not connected on this Mac",
            }
        base_url = validate_inbox_url(host_cfg["url"])
        endpoint = f"{base_url}/v1/ingest/ping"
        token = host_cfg["bearer_token"]
        delivery_id = uuid.uuid4().hex
        resp = _http_request(
            method="GET",
            url=endpoint,
            token=token,
            delivery_id=delivery_id,
            payload_bytes=None,
            timeout_seconds=timeout_seconds,
        )
        safe_err = _sanitize_diag(resp["error"], secrets=(token,))
        return {
            "ok": bool(resp["ok"]),
            "mode": "host",
            "factory": None,
            "host_id": host_cfg["host_id"],
            "host_label": host_cfg["host_label"],
            "url": base_url,
            "endpoint": endpoint,
            "http_status": resp["status"],
            "delivery_id": delivery_id,
            "latency_ms": resp["latency_ms"],
            "token_present": True,
            "error_code": "" if resp["ok"] else resp["error_code"],
            "error": "" if resp["ok"] else safe_err,
        }

    policy = resolve_effective_inbox_policy(factory)
    raw_url = policy.get("url")
    if not raw_url:
        return {
            "ok": False,
            "mode": policy.get("mode", "none"),
            "factory": factory.name,
            "host_id": policy.get("host_id"),
            "host_label": policy.get("host_label"),
            "url": None,
            "endpoint": None,
            "http_status": None,
            "delivery_id": None,
            "latency_ms": 0,
            "token_present": False,
            "error_code": "not_configured",
            "error": f"Inbox URL is not configured for factory `{factory.name}`",
        }
    base_url = validate_inbox_url(raw_url)
    endpoint = f"{base_url}/v1/ingest/ping"

    try:
        if policy.get("mode") == "host":
            host_cfg = read_host_inbox_config(strict=True)
            token = host_cfg["bearer_token"] if host_cfg else None
        else:
            token = read_factory_inbox_secret(factory)
    except RunweldError as exc:
        return {
            "ok": False,
            "mode": policy.get("mode", "none"),
            "factory": factory.name,
            "host_id": policy.get("host_id"),
            "host_label": policy.get("host_label"),
            "url": base_url,
            "endpoint": endpoint,
            "http_status": None,
            "delivery_id": None,
            "latency_ms": 0,
            "token_present": False,
            "error_code": "bad_token",
            "error": _sanitize_diag(exc.message),
        }

    if not token:
        return {
            "ok": False,
            "mode": policy.get("mode", "none"),
            "factory": factory.name,
            "host_id": policy.get("host_id"),
            "host_label": policy.get("host_label"),
            "url": base_url,
            "endpoint": endpoint,
            "http_status": None,
            "delivery_id": None,
            "latency_ms": 0,
            "token_present": False,
            "error_code": "missing_token",
            "error": f"Local Inbox bearer token is missing for factory `{factory.name}`",
        }

    delivery_id = uuid.uuid4().hex
    resp = _http_request(
        method="GET",
        url=endpoint,
        token=token,
        delivery_id=delivery_id,
        payload_bytes=None,
        timeout_seconds=timeout_seconds,
    )
    safe_err = _sanitize_diag(resp["error"], secrets=(token,))
    return {
        "ok": bool(resp["ok"]),
        "mode": policy.get("mode", "factory"),
        "factory": factory.name,
        "host_id": policy.get("host_id"),
        "host_label": policy.get("host_label"),
        "url": base_url,
        "endpoint": endpoint,
        "http_status": resp["status"],
        "delivery_id": delivery_id,
        "latency_ms": resp["latency_ms"],
        "token_present": True,
        "error_code": "" if resp["ok"] else resp["error_code"],
        "error": "" if resp["ok"] else safe_err,
    }


def sync_inbox_scope(
    *,
    factory_name: str | None = None,
    project: ProjectRef | None = None,
    task_ref: TaskRef | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_items: int = 200,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Enqueue and synchronously flush Inbox updates for a factory, project, or single task."""
    catalog_sync: dict[str, Any] | None = None
    if is_host_inbox_enabled():
        catalog_sync = sync_host_factories(force=True, timeout_seconds=timeout_seconds, db_file=db_file)

    eff_factory = factory_name
    eff_project_id: int | None = None
    eff_task_pk: int | None = None

    if task_ref is not None:
        tasks = [(task_ref, db.load_task_state(task_ref.pk, db_file=db_file))]
        eff_factory = task_ref.project.factory.name
        eff_project_id = task_ref.project.id
        eff_task_pk = task_ref.pk
    elif project is not None:
        tasks = db.list_tasks(project_id=project.id, db_file=db_file)
        eff_factory = project.factory.name
        eff_project_id = project.id
    else:
        tasks = db.list_tasks(factory_name=factory_name, db_file=db_file)

    enqueued = 0
    skipped = 0
    for tref, _st in tasks:
        policy = resolve_effective_inbox_policy(tref.project.factory, tref.project)
        if not policy["enabled"]:
            skipped += 1
            continue
        if db.enqueue_inbox_for_task(tref.pk, kind="session", db_file=db_file):
            enqueued += 1
        fr_meta = db.get_final_report_meta(tref.pk, db_file=db_file)
        if fr_meta is not None and fr_meta.get("status") == "ready":
            if db.enqueue_inbox_for_task(tref.pk, kind="final_report", db_file=db_file):
                enqueued += 1

    now_iso = utc_now()
    db.reset_inbox_outbox_backoff(
        factory_name=eff_factory,
        project_id=eff_project_id,
        task_pk=eff_task_pk,
        include_paused=True,
        include_failed=True,
        now=now_iso,
        db_file=db_file,
    )

    total_claimed = 0
    total_delivered = 0
    total_retried = 0
    total_paused = 0
    total_failed = 0
    all_results: list[dict[str, Any]] = []

    remaining = max(1, int(max_items))
    while remaining > 0:
        batch_limit = min(20, remaining)
        batch = flush_inbox_outbox(
            limit=batch_limit,
            factory_name=eff_factory,
            project_id=eff_project_id,
            task_pk=eff_task_pk,
            timeout_seconds=timeout_seconds,
            claim_now=now_iso,
            db_file=db_file,
        )
        claimed_n = int(batch["claimed"])
        if claimed_n == 0:
            break
        total_claimed += claimed_n
        total_delivered += int(batch["delivered"])
        total_retried += int(batch["retried"])
        total_paused += int(batch["paused"])
        total_failed += int(batch["failed"])
        all_results.extend(batch["results"])
        remaining -= claimed_n

    # Clear in-process wake flag since we just flushed synchronously
    db.consume_inbox_wake_needed()

    outbox = db.summarize_inbox_outbox(
        factory_name=eff_factory,
        project_id=eff_project_id,
        db_file=db_file,
    )
    catalog_ok = True if catalog_sync is None or catalog_sync.get("skipped") else bool(catalog_sync.get("ok"))
    res: dict[str, Any] = {
        "ok": catalog_ok and total_failed == 0 and total_paused == 0 and total_retried == 0,
        "enqueued": enqueued,
        "skipped": skipped,
        "claimed": total_claimed,
        "delivered": total_delivered,
        "retried": total_retried,
        "paused": total_paused,
        "failed": total_failed,
        "results": all_results,
        "outbox": outbox,
    }
    if catalog_sync is not None:
        res["catalog_sync"] = catalog_sync
    return res


def get_inbox_status(
    *,
    factory_name: str | None = None,
    recent_error_limit: int = 10,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Return secret-free host connection, effective Inbox policy, opted-out projects, token presence, outbox counts, and recent errors."""
    host_cfg: dict[str, Any] | None = None
    host_error = ""
    try:
        host_cfg = read_host_inbox_config(strict=True)
    except RunweldError as exc:
        host_error = _sanitize_diag(exc.message)

    all_factories = db.list_factories(db_file=db_file)
    all_projects = db.list_projects(db_file=db_file)
    projects_by_factory: dict[str, list[ProjectRef]] = {}
    for proj in all_projects:
        projects_by_factory.setdefault(proj.factory.name, []).append(proj)

    host_factories_summary: list[dict[str, Any]] = []
    for fac in all_factories:
        try:
            fpol = resolve_effective_inbox_policy(fac)
            fac_enabled = bool(fpol["enabled"])
        except RunweldError:
            fac_enabled = False
        slugs = sorted({p.slug for p in projects_by_factory.get(fac.name, [])})
        host_factories_summary.append(
            {
                "name": fac.name,
                "projects": slugs,
                "enabled": fac_enabled,
            }
        )

    host_connected = bool(
        host_cfg
        and host_cfg.get("enabled") is True
        and host_cfg.get("url")
        and host_cfg.get("host_id")
        and host_cfg.get("bearer_token")
    )
    host_status: dict[str, Any] = {
        "connected": host_connected,
        "url": host_cfg["url"] if host_cfg else None,
        "host_id": host_cfg["host_id"] if host_cfg else None,
        "host_label": host_cfg["host_label"] if host_cfg else None,
        "connected_at": host_cfg["connected_at"] if host_cfg else None,
        "token_present": bool(host_cfg and host_cfg.get("bearer_token")),
        "factories": host_factories_summary,
    }
    if host_error:
        host_status["error"] = host_error

    if factory_name is not None:
        fac = db.get_factory(factory_name, db_file=db_file)
        if fac is None:
            raise RunweldError(
                "missing-factory",
                f"factory {factory_name!r} is not registered",
                "run `runweld factory list` to inspect registered factories",
            )
        factories = [fac]
    else:
        factories = all_factories

    fac_entries: list[dict[str, Any]] = []
    for fac in factories:
        config_error = ""
        try:
            policy = resolve_effective_inbox_policy(fac)
        except RunweldError as exc:
            config_error = _sanitize_diag(exc.message)
            policy = {
                "mode": "none",
                "enabled": False,
                "factory_enabled": False,
                "factory_opted_out": False,
                "project_opted_out": False,
                "host_id": None,
                "host_label": None,
                "url": None,
                "recipient": None,
                "fields": [],
                "attachments": "inline",
            }

        token_present = False
        token_error = ""
        if policy.get("mode") == "host":
            token_present = bool(host_cfg and host_cfg.get("bearer_token"))
            if host_error:
                token_error = host_error
        else:
            try:
                token_present = bool(read_factory_inbox_secret(fac))
            except RunweldError as exc:
                token_error = _sanitize_diag(exc.message)

        opted_out: list[str] = []
        for proj in projects_by_factory.get(fac.name, []):
            try:
                ppol = resolve_effective_inbox_policy(fac, proj)
                if ppol.get("project_opted_out"):
                    opted_out.append(proj.slug)
            except RunweldError:
                continue

        outbox_counts = db.summarize_inbox_outbox(factory_name=fac.name, db_file=db_file)
        rows = db.list_inbox_outbox(factory_name=fac.name, db_file=db_file)
        recent_errors: list[dict[str, Any]] = []
        for row in rows:
            if row["status"] in ("paused", "failed") or row["last_error"]:
                recent_errors.append(
                    {
                        "project": row["project"],
                        "task_id": row["task_id"],
                        "kind": row["kind"],
                        "status": row["status"],
                        "attempts": row["attempts"],
                        "http_status": row["last_http_status"],
                        "error_code": row["last_error_code"],
                        "error": redact_inbox_secret(row["last_error"]),
                        "next_attempt_at": row["next_attempt_at"],
                        "updated_at": row["updated_at"],
                    }
                )
                if len(recent_errors) >= max(0, int(recent_error_limit)):
                    break

        entry: dict[str, Any] = {
            "factory": fac.name,
            "mode": policy.get("mode", "none"),
            "enabled": bool(policy["enabled"]),
            "factory_opted_out": bool(policy.get("factory_opted_out", False)),
            "url": policy["url"],
            "recipient": policy["recipient"],
            "fields": list(policy["fields"]),
            "attachments": policy["attachments"],
            "token_present": token_present,
            "opted_out_projects": sorted(opted_out),
            "outbox": outbox_counts,
            "recent_errors": recent_errors,
        }
        if config_error:
            entry["config_error"] = config_error
        if token_error:
            entry["token_error"] = token_error
        fac_entries.append(entry)

    return {
        "host": host_status,
        "factories": fac_entries,
        "outbox": db.summarize_inbox_outbox(factory_name=factory_name, db_file=db_file),
    }


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "build_host_factories_catalog",
    "connect_inbox_host",
    "disconnect_inbox_host",
    "flush_inbox_outbox",
    "get_inbox_status",
    "probe_inbox_connection",
    "sync_host_factories",
    "sync_inbox_scope",
]
