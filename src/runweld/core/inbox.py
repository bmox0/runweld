"""Versioned Runweld Inbox v1 ingest contract, policy validation, and payload builders (Layer 0)."""

from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
import re
import tomllib
from typing import Any
import urllib.parse

from runweld.core.final_report import (
    ALLOWED_IMAGE_MIME_TYPES,
    FINAL_REPORT_STATUSES,
    HEX_SHA_RE,
    MAX_IMAGE_BYTES,
    MAX_SCREENSHOTS_NOTE_CHARS,
    SCREENSHOT_KINDS,
    final_report_schema,
    find_local_paths,
    find_report_secrets,
    redact_report_secrets,
    sanitize_text,
    validate_commands,
    validate_commits,
    validate_concise_text,
    validate_done_cases,
    validate_final_report,
    validate_rounds,
    validate_screenshot_entry,
)
from runweld.core.io import atomic_write_text, sha256_text, toml_str, toml_val
from runweld.core.models import host_inbox_path
from runweld.core.phase_graph import phase_dependencies
from runweld.core.schema import MAX_TASK_TITLE_CHARS, STAGES, derive_task_title, utc_now
from runweld.errors import RunweldError

INBOX_CONTRACT_VERSION = 1
INBOX_HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

INBOX_HEADER_CONTRACT_VERSION = "X-Runweld-Contract-Version"
INBOX_HEADER_DELIVERY_ID = "X-Runweld-Delivery-Id"

INBOX_ALLOWED_FIELDS = (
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
)
INBOX_DEFAULT_FIELDS = INBOX_ALLOWED_FIELDS

INBOX_ATTACHMENT_MODES = ("inline", "none")
INBOX_DEFAULT_ATTACHMENTS = "inline"

INBOX_SESSION_NOTIFY_HINTS = (
    "none",
    "waiting_human",
    "blocked",
    "completed",
    "cancelled",
)
INBOX_NOTIFY_HINTS = (
    *INBOX_SESSION_NOTIFY_HINTS,
    "final_report_ready",
)

INBOX_TASK_STATUSES = ("active", "completed", "cancelled", "merged")
INBOX_DISPLAY_STATES = ("running", "waiting", "blocked", "idle", "completed", "cancelled")

INBOX_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

INBOX_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "token",
        "bearer_token",
        "secret",
        "api_key",
        "password",
        "authorization",
    }
)

INBOX_FACTORY_ALLOWED_KEYS = frozenset({"enabled", "url", "recipient", "fields", "attachments"})
INBOX_PROJECT_ALLOWED_KEYS = frozenset({"enabled"})

INBOX_SESSION_ENVELOPE_FIELDS = (
    "contract_version",
    "kind",
    "letter_id",
    "recipient",
    "factory",
    "project",
    "task_id",
    "folder",
    "seq",
    "sent_at",
    "status",
    "stage",
    "display_state",
    "updated_at",
    "created_at",
    "last_activity_at",
    "final_report_status",
    "final_report_revision",
    "notify_hint",
    "notify_key",
)

INBOX_SESSION_OPTIONAL_ENVELOPE_FIELDS = ("attachments_mode",)

_SESSION_PHASE_FIELDS = ("id", "title", "status", "waits")
_SESSION_PHASE_OPTIONAL_FIELDS = ("summary", "commits")
_SESSION_PHASE_ALLOWED_FIELDS = (*_SESSION_PHASE_FIELDS, *_SESSION_PHASE_OPTIONAL_FIELDS)

INBOX_QA_STATUSES = ("waiting", "answered")
INBOX_SPEC_KINDS = ("new", "updated", "removed")
_RUN_CONFIG_FIELDS = ("profile", "build", "review", "judge", "integration", "max_rounds")
_CHECKS_COMMAND_PATH_RE = re.compile(r"^checks\.commands\[\d+\]\.command$")
_SESSION_SCREENSHOT_BASE64_PATH_RE = re.compile(r"^screenshots\.items\[\d+\]\.data_base64$")
_FINAL_REPORT_SCREENSHOT_BASE64_PATH_RE = re.compile(
    r"^final_report\.sections\[\d+\]\.items\[\d+\]\.data_base64$"
)

INBOX_FINAL_REPORT_ENVELOPE_FIELDS = (
    "contract_version",
    "kind",
    "letter_id",
    "recipient",
    "factory",
    "project",
    "task_id",
    "folder",
    "seq",
    "sent_at",
    "attachments_mode",
    "notify_hint",
    "notify_key",
    "final_report",
)

_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "pid",
        "pids",
        "worktree",
        "task_dir",
        "checkout",
        "log_path",
        "terminal",
        "terminals",
        "hc_session",
        "command",
        "commands",
        "token",
        "bearer_token",
        "secret",
        "api_key",
        "password",
        "authorization",
    }
)

_BEARER_HEADER_RE = re.compile(r"(Authorization\s*:\s*Bearer\s+)(\S+)", re.IGNORECASE)
_BEARER_TOKEN_RE = re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_single_line_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip()) and "\n" not in val and "\r" not in val and "\0" not in val


def _is_iso_utc(val: Any) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    text = val.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return False
    return dt.tzinfo is not None


def redact_inbox_secret(text: Any, *secrets: str | None) -> str:
    """Scrub bearer tokens and Authorization headers from text before logging or persistence."""
    if text is None:
        return ""
    out = text if isinstance(text, str) else str(text)
    if not out:
        return ""
    unique_secrets = sorted(
        {s.strip() for s in secrets if isinstance(s, str) and s.strip()},
        key=len,
        reverse=True,
    )
    for sec in unique_secrets:
        out = out.replace(sec, "[redacted]")
        encoded = urllib.parse.quote(sec, safe="")
        if encoded != sec:
            out = out.replace(encoded, "[redacted]")
    out = _BEARER_HEADER_RE.sub(r"\1[redacted]", out)
    out = _BEARER_TOKEN_RE.sub(r"\1[redacted]", out)
    return out


def validate_inbox_url(url: Any) -> str:
    """Validate and normalize an Inbox base URL.

    Non-loopback URLs must use `https://` with no embedded credentials, query string, or fragment.
    `http://` is permitted only for loopback hosts (`127.0.0.1`, `localhost`, `[::1]`).
    """
    if not _is_single_line_str(url):
        raise RunweldError(
            "bad-inbox-url",
            f"invalid Inbox URL {url!r} (expected a non-empty single-line URL)",
            "provide an https:// URL (or http:// for localhost/127.0.0.1/[::1])",
        )
    assert isinstance(url, str)
    cleaned = url.strip()
    if any(ch.isspace() for ch in cleaned):
        raise RunweldError(
            "bad-inbox-url",
            f"invalid Inbox URL {cleaned!r} (whitespace is not allowed)",
            "provide a valid URL without whitespace",
        )
    if "?" in cleaned or "#" in cleaned:
        raise RunweldError(
            "bad-inbox-url",
            f"Inbox URL must not include a query string or fragment: {cleaned!r}",
            "remove any `?query` or `#fragment` from the Inbox base URL",
        )
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise RunweldError(
            "bad-inbox-url",
            f"malformed Inbox URL {cleaned!r}: {exc}",
            "provide a valid https:// URL",
        ) from None

    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise RunweldError(
            "bad-inbox-url",
            f"unsupported Inbox URL scheme {parsed.scheme!r} (expected https://)",
            "use https:// (http:// is allowed only for loopback hosts)",
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise RunweldError(
            "bad-inbox-url",
            "Inbox URL must not embed credentials",
            "remove user:password@ from the URL and store the bearer token via `--token-stdin` or `--token-env`",
        )
    if parsed.query or parsed.fragment:
        raise RunweldError(
            "bad-inbox-url",
            f"Inbox URL must not include a query string or fragment: {cleaned!r}",
            "remove any `?query` or `#fragment` from the Inbox base URL",
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise RunweldError(
            "bad-inbox-url",
            f"Inbox URL is missing a hostname: {cleaned!r}",
            "provide a full URL like `https://inbox.example.com`",
        )
    try:
        port = parsed.port
    except ValueError:
        raise RunweldError(
            "bad-inbox-url",
            f"Inbox URL has an invalid port: {cleaned!r}",
            "use a valid TCP port (1-65535)",
        ) from None
    if port is not None and not (1 <= port <= 65535):
        raise RunweldError(
            "bad-inbox-url",
            f"Inbox URL port out of range: {port}",
            "use a valid TCP port (1-65535)",
        )

    is_loopback = host in INBOX_LOOPBACK_HOSTS
    if scheme == "http" and not is_loopback:
        raise RunweldError(
            "bad-inbox-url",
            f"non-loopback Inbox URL must use https:// (got {cleaned!r})",
            "use https:// for remote hosts (`http://` is permitted only for 127.0.0.1, localhost, or [::1])",
        )

    return cleaned.rstrip("/")


def _check_forbidden_secret_keys(mapping: dict[str, Any], *, location: str) -> None:
    for key in mapping:
        if isinstance(key, str) and key.strip().lower() in INBOX_FORBIDDEN_SECRET_KEYS:
            raise RunweldError(
                "forbidden-inbox-secret",
                f"secret key {key!r} is forbidden in {location}",
                "store Inbox bearer tokens only in machine-local `$RUNWELD_STATE_DIR/local/<factory>/inbox.toml` via `runweld inbox configure --token-stdin`",
            )


def validate_factory_inbox_policy(raw: Any) -> dict[str, Any]:
    """Validate and normalize portable `[inbox]` policy from `factory.toml`."""
    if raw is None or raw == {}:
        return {
            "enabled": False,
            "url": None,
            "recipient": None,
            "fields": list(INBOX_DEFAULT_FIELDS),
            "attachments": INBOX_DEFAULT_ATTACHMENTS,
        }
    if not isinstance(raw, dict):
        raise RunweldError(
            "bad-inbox-config",
            "[inbox] must be a TOML table",
            "configure `[inbox]` with `enabled`, `url`, `recipient`, `fields`, and `attachments`",
        )

    _check_forbidden_secret_keys(raw, location="factory.toml [inbox]")

    unknown = sorted(set(raw.keys()) - INBOX_FACTORY_ALLOWED_KEYS)
    if unknown:
        raise RunweldError(
            "bad-inbox-config",
            f"unknown [inbox] key(s) in factory.toml: {', '.join(unknown)}",
            f"allowed [inbox] keys: {', '.join(sorted(INBOX_FACTORY_ALLOWED_KEYS))}",
        )

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise RunweldError(
            "bad-inbox-config",
            f"invalid [inbox].enabled {enabled!r} (expected boolean)",
            "set `[inbox].enabled` to `true` or `false`",
        )

    raw_url = raw.get("url")
    if raw_url is None or raw_url == "":
        url: str | None = None
    else:
        url = validate_inbox_url(raw_url)

    raw_recipient = raw.get("recipient")
    if raw_recipient is None or raw_recipient == "":
        recipient: str | None = None
    elif isinstance(raw_recipient, str) and _is_single_line_str(raw_recipient):
        recipient = raw_recipient.strip()
        if len(recipient) > 128:
            raise RunweldError(
                "bad-inbox-config",
                "[inbox].recipient exceeds 128 characters",
                "use a short recipient identifier",
            )
    else:
        raise RunweldError(
            "bad-inbox-config",
            f"invalid [inbox].recipient {raw_recipient!r} (expected non-empty single-line string)",
            "set `[inbox].recipient` to a non-empty single-line identifier",
        )

    if enabled:
        if url is None:
            raise RunweldError(
                "bad-inbox-config",
                "[inbox].url is required when [inbox].enabled = true",
                "set `[inbox].url` to an https:// endpoint (or loopback http:// for local testing)",
            )
        if recipient is None:
            raise RunweldError(
                "bad-inbox-config",
                "[inbox].recipient is required when [inbox].enabled = true",
                "set `[inbox].recipient` to the target Inbox recipient identifier",
            )

    raw_fields = raw.get("fields")
    if raw_fields is None:
        fields = list(INBOX_DEFAULT_FIELDS)
    else:
        if not isinstance(raw_fields, list):
            raise RunweldError(
                "bad-inbox-config",
                "[inbox].fields must be a list of allowed field names",
                f"allowed fields: {', '.join(INBOX_ALLOWED_FIELDS)}",
            )
        fields = []
        for item in raw_fields:
            if not isinstance(item, str) or item not in INBOX_ALLOWED_FIELDS:
                raise RunweldError(
                    "bad-inbox-config",
                    f"invalid [inbox].fields entry {item!r} (allowed: {', '.join(INBOX_ALLOWED_FIELDS)})",
                    f"choose from: {', '.join(INBOX_ALLOWED_FIELDS)}",
                )
            if item not in fields:
                fields.append(item)

    raw_attachments = raw.get("attachments")
    if raw_attachments is None:
        attachments = INBOX_DEFAULT_ATTACHMENTS
    elif isinstance(raw_attachments, str) and raw_attachments in INBOX_ATTACHMENT_MODES:
        attachments = raw_attachments
    else:
        raise RunweldError(
            "bad-inbox-config",
            f"invalid [inbox].attachments {raw_attachments!r} (expected {' | '.join(INBOX_ATTACHMENT_MODES)})",
            "set `[inbox].attachments` to `\"inline\"` or `\"none\"`",
        )

    return {
        "enabled": enabled,
        "url": url,
        "recipient": recipient,
        "fields": fields,
        "attachments": attachments,
    }


def validate_project_inbox_override(raw: Any) -> dict[str, Any]:
    """Validate optional `[inbox]` override in `projects/<slug>/project.toml`."""
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise RunweldError(
            "bad-inbox-config",
            "project [inbox] must be a TOML table",
            "set `[inbox]` with `enabled = false` in project.toml to opt out",
        )

    _check_forbidden_secret_keys(raw, location="project.toml [inbox]")

    unknown = sorted(set(raw.keys()) - INBOX_PROJECT_ALLOWED_KEYS)
    if unknown:
        raise RunweldError(
            "bad-inbox-config",
            f"unsupported project [inbox] key(s): {', '.join(unknown)}",
            "projects only support `[inbox].enabled = false` to opt out of factory Inbox publication",
        )

    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise RunweldError(
            "bad-inbox-config",
            f"invalid project [inbox].enabled {enabled!r} (expected boolean)",
            "set `[inbox].enabled = false` to opt out",
        )
    return {"enabled": enabled}


def validate_host_id(host_id: Any) -> str:
    """Validate a host identifier matching `^[a-z0-9][a-z0-9_-]{1,31}$`."""
    if not isinstance(host_id, str) or not INBOX_HOST_ID_RE.match(host_id.strip()):
        raise RunweldError(
            "bad-host-id",
            f"invalid Inbox host_id {host_id!r} (expected pattern {INBOX_HOST_ID_RE.pattern})",
            "reconnect this Mac with `runweld inbox connect`",
        )
    return host_id.strip()


def validate_host_label(label: Any) -> str:
    """Validate a human-friendly host label (single-line, 1..128 chars)."""
    if not _is_single_line_str(label):
        raise RunweldError(
            "bad-host-label",
            f"invalid Inbox host label {label!r} (expected non-empty single-line string)",
            "pass a short single-line label such as `Mac Mini`",
        )
    assert isinstance(label, str)
    cleaned = label.strip()
    if len(cleaned) > 128:
        raise RunweldError(
            "bad-host-label",
            "Inbox host label exceeds 128 characters",
            "use a shorter host label",
        )
    return cleaned


def read_host_inbox_config(*, path: Path | None = None, strict: bool = False) -> dict[str, Any] | None:
    """Read and validate machine-local host Inbox configuration (`$RUNWELD_STATE_DIR/local/inbox.toml`)."""
    target = host_inbox_path() if path is None else path
    if not target.exists() and not target.is_symlink():
        return None
    try:
        if target.is_symlink() or not target.is_file():
            raise RunweldError(
                "bad-inbox-host-config",
                f"{target} must be a regular file",
                "re-run `runweld inbox connect` or remove the invalid local/inbox.toml file",
            )
        data = tomllib.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RunweldError(
                "bad-inbox-host-config",
                f"{target} must decode to a TOML table",
                "re-run `runweld inbox connect`",
            )
        enabled = data.get("enabled", False)
        if not isinstance(enabled, bool):
            raise RunweldError(
                "bad-inbox-host-config",
                f"invalid host inbox enabled value {enabled!r} (expected boolean)",
                "re-run `runweld inbox connect`",
            )
        url = validate_inbox_url(data.get("url"))
        host_id = validate_host_id(data.get("host_id"))
        raw_label = data.get("host_label")
        host_label = validate_host_label(raw_label if raw_label not in (None, "") else host_id)
        raw_token = data.get("bearer_token")
        if not _is_single_line_str(raw_token):
            raise RunweldError(
                "bad-inbox-host-config",
                f"invalid or missing bearer_token in {target}",
                "re-run `runweld inbox connect`",
            )
        assert isinstance(raw_token, str)
        bearer_token = raw_token.strip()
        raw_connected_at = data.get("connected_at")
        connected_at = str(raw_connected_at).strip() if isinstance(raw_connected_at, str) else ""
        return {
            "enabled": enabled,
            "url": url,
            "host_id": host_id,
            "host_label": host_label,
            "bearer_token": bearer_token,
            "connected_at": connected_at,
            "path": str(target),
        }
    except (OSError, tomllib.TOMLDecodeError, RunweldError) as exc:
        if strict:
            if isinstance(exc, RunweldError):
                raise
            raise RunweldError(
                "bad-inbox-host-config",
                f"cannot read {target}: {exc}",
                "re-run `runweld inbox connect` or `runweld inbox disconnect`",
            ) from None
        return None


def is_host_inbox_enabled(*, path: Path | None = None) -> bool:
    """Return True when machine-local host Inbox connection is valid and enabled."""
    cfg = read_host_inbox_config(path=path, strict=False)
    return bool(
        cfg
        and cfg.get("enabled") is True
        and cfg.get("url")
        and cfg.get("host_id")
        and cfg.get("bearer_token")
    )


def write_host_inbox_config(
    *,
    url: str,
    host_id: str,
    host_label: str,
    bearer_token: str,
    connected_at: str | None = None,
    enabled: bool = True,
    path: Path | None = None,
) -> Path:
    """Atomically write machine-local host Inbox connection file with strict mode 0600."""
    norm_url = validate_inbox_url(url)
    norm_host_id = validate_host_id(host_id)
    norm_label = validate_host_label(host_label)
    if not _is_single_line_str(bearer_token):
        raise RunweldError(
            "bad-inbox-secret",
            "Inbox host bearer token must be a non-empty single-line string",
            "re-run `runweld inbox connect`",
        )
    assert isinstance(bearer_token, str)
    clean_token = bearer_token.strip()
    ts = str(connected_at or utc_now()).strip()

    lines = [
        "# Machine-local Runweld Inbox host connection (mode 0600, never committed)",
        f"enabled = {toml_val(bool(enabled))}",
        f"url = {toml_str(norm_url)}",
        f"host_id = {toml_str(norm_host_id)}",
        f"host_label = {toml_str(norm_label)}",
        f"bearer_token = {toml_str(clean_token)}",
        f"connected_at = {toml_str(ts)}",
        "",
    ]
    target = host_inbox_path() if path is None else path
    atomic_write_text(target, "\n".join(lines), mode=0o600)
    return target


def clear_host_inbox_config(*, path: Path | None = None) -> bool:
    """Remove machine-local host Inbox connection file if present."""
    target = host_inbox_path() if path is None else path
    if target.is_symlink() or target.exists():
        target.unlink()
        return True
    return False


def is_inbox_enabled_for_paths(
    factory_config_path: Path,
    project_config_path: Path | None = None,
) -> bool:
    """Pure Layer-0 check whether Inbox publication is effectively enabled for given config paths.

    Precedence:
    1. Explicit `project.toml` `[inbox].enabled = false` -> False.
    2. Explicit `factory.toml` `[inbox].enabled = false` -> False.
    3. Valid machine-local `$RUNWELD_STATE_DIR/local/inbox.toml` (`enabled = true`, valid `url`,
       valid `host_id`, non-empty `bearer_token`) -> True (default-ON across all factories).
    4. Legacy per-factory `[inbox]` in `factory.toml` (`enabled = true`, valid `url`, non-empty `recipient`).

    Designed for atomic Layer-1 state enqueue hooks: never raises on missing or malformed files.
    """
    if project_config_path is not None and (project_config_path.exists() or project_config_path.is_symlink()):
        try:
            if project_config_path.is_symlink() or not project_config_path.is_file():
                return False
            pdata = tomllib.loads(project_config_path.read_text(encoding="utf-8"))
            if not isinstance(pdata, dict):
                return False
            _check_forbidden_secret_keys(pdata, location="project.toml")
            poverride = validate_project_inbox_override(pdata.get("inbox"))
            if poverride.get("enabled") is False:
                return False
        except (OSError, tomllib.TOMLDecodeError, RunweldError):
            return False

    fpolicy: dict[str, Any] | None = None
    factory_opted_out = False
    try:
        if factory_config_path.is_symlink() or not factory_config_path.is_file():
            return False
        fdata = tomllib.loads(factory_config_path.read_text(encoding="utf-8"))
        if not isinstance(fdata, dict):
            return False
        _check_forbidden_secret_keys(fdata, location="factory.toml")
        raw_inbox = fdata.get("inbox")
        fpolicy = validate_factory_inbox_policy(raw_inbox)
        factory_opted_out = isinstance(raw_inbox, dict) and raw_inbox.get("enabled") is False
    except (OSError, tomllib.TOMLDecodeError, RunweldError):
        return False

    if factory_opted_out:
        return False

    if is_host_inbox_enabled():
        return True

    return bool(fpolicy and fpolicy["enabled"])


def build_letter_id(
    factory: str,
    project_slug: str,
    folder: str,
    *,
    host_id: str | None = None,
) -> str:
    """Build the canonical dated `letter_id`.

    - Host-scoped (multi-host): `<host_id>@<factory>/<project>:<YYYY-MM-DD>-<task_id>`
    - Legacy (single-factory):  `<factory>/<project>:<YYYY-MM-DD>-<task_id>`
    """
    f = str(factory).strip()
    p = str(project_slug).strip()
    fld = str(folder).strip()
    if not f or "/" in f or ":" in f or "@" in f:
        raise RunweldError("bad-letter-id", f"invalid factory name {factory!r} for letter_id")
    if not p or "/" in p or ":" in p or "@" in p:
        raise RunweldError("bad-letter-id", f"invalid project slug {project_slug!r} for letter_id")
    if not fld or "/" in fld or ":" in fld or "@" in fld:
        raise RunweldError("bad-letter-id", f"invalid task folder {folder!r} for letter_id")
    base = f"{f}/{p}:{fld}"
    if host_id is not None:
        hid = validate_host_id(host_id)
        return f"{hid}@{base}"
    return base


def _validate_letter_id_matches(letter_id: str, project: str, folder: str) -> str | None:
    base = f"{project}:{folder}"
    if letter_id == base:
        return None
    if "@" in letter_id:
        hid, rest = letter_id.split("@", 1)
        if rest == base and INBOX_HOST_ID_RE.match(hid):
            return None
    return f"letter_id: expected {base!r} or '<host_id>@{base}', got {letter_id!r}"


def encode_letter_id_segment(letter_id: str) -> str:
    """RFC 3986 percent-encode `letter_id` as a single path segment (`/` -> `%2F`, `:` -> `%3A`)."""
    if not _is_nonempty_str(letter_id):
        raise RunweldError("bad-letter-id", "letter_id must be a non-empty string")
    return urllib.parse.quote(letter_id, safe="")


def compute_session_notify(
    *,
    letter_id: str,
    display_state: str,
    stage: str,
    status: str = "active",
    checkpoint: str | None = None,
    outcome: str | None = None,
    reason: str | None = None,
    questions: list[str] | None = None,
) -> tuple[str, str]:
    """Compute deterministic `(notify_hint, notify_key)` for a Session update."""
    if display_state == "waiting":
        norm_questions = [str(q).strip() for q in (questions or []) if str(q).strip()]
        basis: dict[str, Any] = {
            "stage": stage,
            "checkpoint": str(checkpoint or ""),
            "questions": norm_questions,
        }
        if not norm_questions and reason:
            basis["reason"] = str(reason).strip()
        fp = sha256_text(json.dumps(basis, sort_keys=True, ensure_ascii=False))[:12]
        return ("waiting_human", f"session:{letter_id}:waiting_human:{stage}:{checkpoint or 'ask'}:{fp}")

    if display_state == "blocked":
        basis = {
            "stage": stage,
            "outcome": str(outcome or ""),
            "reason": str(reason or "").strip(),
        }
        fp = sha256_text(json.dumps(basis, sort_keys=True, ensure_ascii=False))[:12]
        return ("blocked", f"session:{letter_id}:blocked:{stage}:{outcome or 'blocked'}:{fp}")

    if display_state == "completed" or status in ("completed", "merged"):
        eff_outcome = str(outcome or status or "completed").strip()
        return ("completed", f"session:{letter_id}:completed:{eff_outcome}")

    if display_state == "cancelled" or status == "cancelled":
        return ("cancelled", f"session:{letter_id}:cancelled")

    return ("none", f"session:{letter_id}:none:{stage}:{display_state}")


def compute_final_report_notify(
    *,
    letter_id: str,
    generated_at: str,
) -> tuple[str, str]:
    """Compute deterministic `(notify_hint, notify_key)` for a ready Final Report.

    Keyed to `generated_at` so cleanup-only refreshes that preserve `generated_at`
    reuse the same `notify_key` without firing duplicate notifications.
    """
    gen = str(generated_at or "").strip()
    if not gen or not _is_iso_utc(gen):
        raise RunweldError(
            "invalid-inbox-payload",
            f"generated_at must be a valid ISO-8601 UTC timestamp (got {generated_at!r})",
        )
    return ("final_report_ready", f"final_report:{letter_id}:{gen}")


def _sanitize_value(
    value: Any,
    *,
    path: str = "",
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
    skip_path_patterns: tuple[re.Pattern[str], ...] = (),
) -> Any:
    if isinstance(value, str):
        cleaned = sanitize_text(value, forbidden_roots=forbidden_roots)
        return redact_report_secrets(cleaned, *(secrets or ()))
    if isinstance(value, list):
        return [
            _sanitize_value(
                item,
                path=f"{path}[{idx}]",
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                skip_path_patterns=skip_path_patterns,
            )
            for idx, item in enumerate(value)
        ]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kstr = str(k)
            child_path = f"{path}.{kstr}" if path else kstr
            if (v is None or isinstance(v, str)) and any(pat.match(child_path) for pat in skip_path_patterns):
                out[kstr] = v
            else:
                out[kstr] = _sanitize_value(
                    v,
                    path=child_path,
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                    skip_path_patterns=skip_path_patterns,
                )
        return out
    return value


def _is_allowed_command_key(key_lower: str, child_path: str) -> bool:
    if key_lower == "commands" and child_path == "checks.commands":
        return True
    if key_lower == "command" and _CHECKS_COMMAND_PATH_RE.match(child_path):
        return True
    return False


def _check_payload_safety_recursive(
    value: Any,
    *,
    path: str,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
    skip_path_patterns: tuple[re.Pattern[str], ...] = (),
    check_forbidden_keys: bool = True,
) -> list[str]:
    errors: list[str] = []
    if isinstance(value, str):
        hits = find_local_paths(value, forbidden_roots=forbidden_roots)
        if hits:
            errors.append(f"{path}: contains forbidden local path ({hits[0]!r})")
        for reason in find_report_secrets(value, secrets=secrets):
            label = "forbidden secret value" if reason == "forbidden local secret" else reason
            errors.append(f"{path}: contains {label}")
    elif isinstance(value, dict):
        for k, v in value.items():
            kstr = str(k)
            child_path = f"{path}.{kstr}" if path else kstr
            klower = kstr.lower()
            if (
                check_forbidden_keys
                and klower in _FORBIDDEN_PAYLOAD_KEYS
                and not _is_allowed_command_key(klower, child_path)
            ):
                errors.append(f"{child_path}: forbidden payload key {kstr!r}")
            khits = find_local_paths(kstr, forbidden_roots=forbidden_roots)
            if khits:
                errors.append(f"{child_path}: key contains forbidden local path ({khits[0]!r})")
            for reason in find_report_secrets(kstr, secrets=secrets):
                label = "forbidden secret value" if reason == "forbidden local secret" else reason
                errors.append(f"{child_path}: key contains {label}")
            if (v is None or isinstance(v, str)) and any(pat.match(child_path) for pat in skip_path_patterns):
                continue
            errors.extend(
                _check_payload_safety_recursive(
                    v,
                    path=child_path,
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                    skip_path_patterns=skip_path_patterns,
                    check_forbidden_keys=check_forbidden_keys,
                )
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            errors.extend(
                _check_payload_safety_recursive(
                    item,
                    path=f"{path}[{idx}]",
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                    skip_path_patterns=skip_path_patterns,
                    check_forbidden_keys=check_forbidden_keys,
                )
            )
    return errors


def _validate_session_phase_snapshot(progress: dict[str, Any]) -> list[str]:
    phases = progress["phases"]
    _, graph_error = phase_dependencies(phases, path="progress.phases")
    if graph_error:
        return [graph_error]

    errors: list[str] = []
    for index, phase in enumerate(phases):
        path = f"progress.phases[{index}]"
        for field in phase:
            if field not in _SESSION_PHASE_ALLOWED_FIELDS:
                errors.append(f"{path}.{field}: unexpected field")
        for field in ("title", "status"):
            if not isinstance(phase.get(field), str):
                errors.append(f"{path}.{field}: must be a string")
        if "summary" in phase and phase["summary"] is not None and not isinstance(phase["summary"], str):
            errors.append(f"{path}.summary: must be a string or null")
        if "commits" in phase:
            commits = phase["commits"]
            if not isinstance(commits, list):
                errors.append(f"{path}.commits: must be a list of commit SHAs")
            else:
                for cidx, sha in enumerate(commits):
                    if not isinstance(sha, str) or not HEX_SHA_RE.match(sha):
                        errors.append(f"{path}.commits[{cidx}]: invalid commit SHA {sha!r}")
    if errors:
        return errors

    done = sum(phase["status"] == "done" for phase in phases)
    for field, expected in (("phases_total", len(phases)), ("phases_done", done)):
        actual = progress.get(field)
        if not _is_int(actual) or actual != expected:
            errors.append(f"progress.{field}: must equal {expected} for this phase snapshot")

    first = next((phase for phase in phases if phase["status"] != "done"), None)
    current = progress.get("current_phase")
    if first is None:
        if "current_phase" not in progress or current is not None:
            errors.append("progress.current_phase: must be null when all phases are done")
    else:
        expected_current = {"n": first["id"], "title": first["title"], "status": first["status"]}
        if not isinstance(current, dict) or not _is_int(current.get("n")) or current != expected_current:
            errors.append("progress.current_phase: must match the first unfinished phase (n, title and status)")
    return errors


def _validate_exact_keys(obj: dict[str, Any], expected: tuple[str, ...], *, path: str) -> list[str]:
    errors: list[str] = []
    expected_set = set(expected)
    for k in sorted(set(obj.keys()) - expected_set):
        errors.append(f"{path}: unexpected field {k!r}")
    for k in sorted(expected_set - set(obj.keys())):
        errors.append(f"{path}: missing required field {k!r}")
    return errors


def _validate_session_qa(qa: Any, *, path: str = "qa") -> list[str]:
    if qa is None:
        return []
    if not isinstance(qa, list):
        return [f"{path}: must be a list or null"]
    errors: list[str] = []
    for idx, item in enumerate(qa):
        ip = f"{path}[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{ip}: must be an object")
            continue
        key_errors = _validate_exact_keys(item, ("question", "status", "body"), path=ip)
        if key_errors:
            errors.extend(key_errors)
            continue
        if not _is_nonempty_str(item["question"]):
            errors.append(f"{ip}.question: must be a non-empty string")
        if item["status"] not in INBOX_QA_STATUSES:
            errors.append(f"{ip}.status: must be one of {INBOX_QA_STATUSES}, got {item['status']!r}")
        if item["body"] is not None and not isinstance(item["body"], str):
            errors.append(f"{ip}.body: must be a string or null")
    return errors


def _validate_session_spec(spec: Any, *, path: str = "spec") -> list[str]:
    if spec is None:
        return []
    if not isinstance(spec, list):
        return [f"{path}: must be a list or null"]
    errors: list[str] = []
    for idx, item in enumerate(spec):
        ip = f"{path}[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{ip}: must be an object")
            continue
        key_errors = _validate_exact_keys(item, ("name", "kind", "body"), path=ip)
        if key_errors:
            errors.extend(key_errors)
            continue
        if not _is_nonempty_str(item["name"]):
            errors.append(f"{ip}.name: must be a non-empty string")
        if item["kind"] not in INBOX_SPEC_KINDS:
            errors.append(f"{ip}.kind: must be one of {INBOX_SPEC_KINDS}, got {item['kind']!r}")
        if not isinstance(item["body"], str):
            errors.append(f"{ip}.body: must be a string")
    return errors


def _validate_session_run_config(run_config: Any, *, path: str = "run_config") -> list[str]:
    if run_config is None:
        return []
    if not isinstance(run_config, dict):
        return [f"{path}: must be an object or null"]
    errors = _validate_exact_keys(run_config, _RUN_CONFIG_FIELDS, path=path)
    if errors:
        return errors
    for str_field in ("profile", "build", "review", "judge", "integration"):
        val = run_config[str_field]
        if val is not None and not _is_nonempty_str(val):
            errors.append(f"{path}.{str_field}: must be a non-empty string or null")
    max_rounds = run_config["max_rounds"]
    if max_rounds is not None and (not _is_int(max_rounds) or max_rounds < 0):
        errors.append(f"{path}.max_rounds: must be an integer >= 0 or null")
    return errors


def _validate_session_checks(checks: Any, *, path: str = "checks") -> list[str]:
    if checks is None:
        return []
    if not isinstance(checks, dict):
        return [f"{path}: must be an object or null"]
    errors = _validate_exact_keys(checks, ("commands", "done_cases"), path=path)
    if errors:
        return errors
    errors.extend(validate_commands(checks["commands"], path=f"{path}.commands"))
    errors.extend(validate_done_cases(checks["done_cases"], path=f"{path}.done_cases"))
    return errors


def _validate_session_screenshots(
    screenshots: Any,
    *,
    attachments_mode: str,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    path: str = "screenshots",
) -> list[str]:
    if screenshots is None:
        return []
    if not isinstance(screenshots, dict):
        return [f"{path}: must be an object or null"]
    errors = _validate_exact_keys(screenshots, ("items", "note"), path=path)
    if errors:
        return errors
    errors.extend(
        validate_concise_text(
            screenshots["note"],
            path=f"{path}.note",
            max_chars=MAX_SCREENSHOTS_NOTE_CHARS,
            nullable=True,
            check_headings=False,
            unit="single line",
        )
    )
    items = screenshots["items"]
    if not isinstance(items, list):
        errors.append(f"{path}.items: must be a list")
        return errors
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        ip = f"{path}.items[{idx}]"
        errors.extend(validate_screenshot_entry(item, path=ip, forbidden_roots=forbidden_roots))
        if isinstance(item, dict):
            if "kind" not in item:
                errors.append(f"{ip}.kind: required field (must be one of {SCREENSHOT_KINDS})")
            sid = item.get("id")
            if isinstance(sid, str):
                if sid in seen_ids:
                    errors.append(f"{ip}.id: duplicate screenshot id {sid!r}")
                seen_ids.add(sid)
            if attachments_mode == "none" and (
                item.get("status") == "available" or item.get("data_base64") is not None
            ):
                errors.append(
                    f"{ip}: inline image bytes must be stripped when attachments_mode is 'none'"
                )
    return errors


def _strip_session_screenshots(screenshots: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of Session `screenshots` with available image bytes stripped to `unavailable` entries."""
    out = copy.deepcopy(screenshots)
    items = out.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("status") == "available":
                item["status"] = "unavailable"
                item["unavailable_reason"] = "Omitted by Inbox policy (attachments = none)"
                item["mime_type"] = None
                item["size_bytes"] = None
                item["sha256"] = None
                item["data_base64"] = None
    return out


def validate_session_payload(
    payload: Any,
    *,
    allowed_fields: list[str] | tuple[str, ...] | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Strictly validate a Session v1 ingest payload and return all violations."""
    if not isinstance(payload, dict):
        return ["payload: must be a JSON object"]

    errors: list[str] = []
    env_set = set(INBOX_SESSION_ENVELOPE_FIELDS)
    opt_env_set = set(INBOX_SESSION_OPTIONAL_ENVELOPE_FIELDS)
    opt_allowed = set(INBOX_ALLOWED_FIELDS if allowed_fields is None else allowed_fields)
    unknown_opt = opt_allowed - set(INBOX_ALLOWED_FIELDS)
    if unknown_opt:
        errors.append(f"allowed_fields: unknown field(s) {sorted(unknown_opt)}")

    for req in INBOX_SESSION_ENVELOPE_FIELDS:
        if req not in payload:
            errors.append(f"payload: missing required envelope field {req!r}")
    for extra in sorted(set(payload.keys()) - env_set - opt_env_set - opt_allowed):
        errors.append(f"payload: unexpected or disallowed field {extra!r}")

    if errors:
        return errors

    if not _is_int(payload["contract_version"]) or payload["contract_version"] != INBOX_CONTRACT_VERSION:
        errors.append(
            f"contract_version: expected integer {INBOX_CONTRACT_VERSION}, got {payload['contract_version']!r}"
        )
    if payload["kind"] != "session":
        errors.append(f"kind: expected 'session', got {payload['kind']!r}")

    for field in ("letter_id", "recipient", "factory", "project", "task_id", "folder", "notify_key"):
        if not _is_nonempty_str(payload[field]):
            errors.append(f"{field}: must be a non-empty string")

    if _is_nonempty_str(payload["project"]) and _is_nonempty_str(payload["factory"]):
        if "/" not in payload["project"] or not payload["project"].startswith(f"{payload['factory']}/"):
            errors.append("project: must have format `<factory>/<slug>` matching `factory`")
    if _is_nonempty_str(payload["project"]) and _is_nonempty_str(payload["folder"]):
        lid_err = _validate_letter_id_matches(payload["letter_id"], payload["project"], payload["folder"])
        if lid_err:
            errors.append(lid_err)

    if not _is_int(payload["seq"]) or payload["seq"] < 1:
        errors.append(f"seq: must be an integer >= 1, got {payload['seq']!r}")

    for ts_field in ("sent_at", "updated_at", "created_at"):
        if not _is_iso_utc(payload[ts_field]):
            errors.append(f"{ts_field}: must be an ISO-8601 UTC timestamp")
    if payload["last_activity_at"] is not None and not _is_iso_utc(payload["last_activity_at"]):
        errors.append("last_activity_at: must be an ISO-8601 UTC timestamp or null")

    if payload["status"] not in INBOX_TASK_STATUSES:
        errors.append(f"status: must be one of {INBOX_TASK_STATUSES}, got {payload['status']!r}")
    if payload["stage"] not in STAGES:
        errors.append(f"stage: must be one of {STAGES}, got {payload['stage']!r}")
    if payload["display_state"] not in INBOX_DISPLAY_STATES:
        errors.append(
            f"display_state: must be one of {INBOX_DISPLAY_STATES}, got {payload['display_state']!r}"
        )

    fr_status = payload["final_report_status"]
    if fr_status is not None and fr_status not in FINAL_REPORT_STATUSES:
        errors.append(f"final_report_status: must be one of {FINAL_REPORT_STATUSES} or null, got {fr_status!r}")
    fr_rev = payload["final_report_revision"]
    if fr_rev is not None and (not _is_int(fr_rev) or fr_rev < 1):
        errors.append(f"final_report_revision: must be an integer >= 1 or null, got {fr_rev!r}")

    if payload["notify_hint"] not in INBOX_SESSION_NOTIFY_HINTS:
        errors.append(
            f"notify_hint: must be one of {INBOX_SESSION_NOTIFY_HINTS}, got {payload['notify_hint']!r}"
        )

    eff_attachments_mode = INBOX_DEFAULT_ATTACHMENTS
    if "attachments_mode" in payload:
        att_mode = payload["attachments_mode"]
        if att_mode not in INBOX_ATTACHMENT_MODES:
            errors.append(
                f"attachments_mode: must be one of {INBOX_ATTACHMENT_MODES}, got {att_mode!r}"
            )
        else:
            eff_attachments_mode = att_mode

    # Validate optional allowlisted fields if present
    if "title" in payload and payload["title"] is not None:
        raw_title = payload["title"]
        if not _is_single_line_str(raw_title):
            errors.append("title: must be a non-empty single-line string or null")
        elif len(raw_title.strip()) > MAX_TASK_TITLE_CHARS:
            errors.append(f"title: must be at most {MAX_TASK_TITLE_CHARS} characters")
    for str_opt in ("goal", "reason", "summary"):
        if str_opt in payload and payload[str_opt] is not None and not isinstance(payload[str_opt], str):
            errors.append(f"{str_opt}: must be a string or null")
    for dict_opt in ("progress", "integration", "stats"):
        if dict_opt in payload and payload[dict_opt] is not None and not isinstance(payload[dict_opt], dict):
            errors.append(f"{dict_opt}: must be an object or null")
    progress = payload.get("progress")
    if isinstance(progress, dict):
        if "phases" in progress:
            errors.extend(_validate_session_phase_snapshot(progress))
        if "rounds" in progress and (not _is_int(progress["rounds"]) or progress["rounds"] < 0):
            errors.append("progress.rounds: must be an integer >= 0")
        if "round_items" in progress:
            errors.extend(validate_rounds(progress["round_items"], path="progress.round_items"))
    if "questions" in payload:
        qs = payload["questions"]
        if not isinstance(qs, list) or not all(_is_nonempty_str(q) for q in qs):
            errors.append("questions: must be a list of non-empty strings")
    if "qa" in payload:
        errors.extend(_validate_session_qa(payload["qa"], path="qa"))
    if "spec" in payload:
        errors.extend(_validate_session_spec(payload["spec"], path="spec"))
    if "run_config" in payload:
        errors.extend(_validate_session_run_config(payload["run_config"], path="run_config"))
    if "commits" in payload and payload["commits"] is not None:
        errors.extend(validate_commits(payload["commits"], path="commits"))
    if "checks" in payload:
        errors.extend(_validate_session_checks(payload["checks"], path="checks"))
    if "screenshots" in payload:
        errors.extend(
            _validate_session_screenshots(
                payload["screenshots"],
                attachments_mode=eff_attachments_mode,
                forbidden_roots=forbidden_roots,
                path="screenshots",
            )
        )

    errors.extend(
        _check_payload_safety_recursive(
            payload,
            path="",
            forbidden_roots=forbidden_roots,
            secrets=secrets,
            skip_path_patterns=(_SESSION_SCREENSHOT_BASE64_PATH_RE,),
            check_forbidden_keys=True,
        )
    )
    return errors


def build_session_payload(
    *,
    factory: str,
    project: str,
    task_id: str,
    folder: str,
    recipient: str,
    seq: int,
    status: str,
    stage: str,
    display_state: str,
    created_at: str,
    updated_at: str | None = None,
    last_activity_at: str | None = None,
    final_report_status: str | None = None,
    final_report_revision: int | None = None,
    sent_at: str | None = None,
    letter_id: str | None = None,
    host_id: str | None = None,
    checkpoint: str | None = None,
    outcome: str | None = None,
    notify_hint: str | None = None,
    notify_key: str | None = None,
    attachments_mode: str = INBOX_DEFAULT_ATTACHMENTS,
    selected_fields: list[str] | tuple[str, ...] | None = None,
    title: str | None = None,
    goal: str | None = None,
    reason: str | None = None,
    progress: dict[str, Any] | None = None,
    questions: list[str] | None = None,
    qa: list[dict[str, Any]] | None = None,
    summary: str | None = None,
    spec: list[dict[str, Any]] | None = None,
    run_config: dict[str, Any] | None = None,
    commits: list[dict[str, Any]] | None = None,
    checks: dict[str, Any] | None = None,
    screenshots: dict[str, Any] | None = None,
    integration: dict[str, Any] | None = None,
    stats: dict[str, Any] | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Assemble, sanitize, and strictly validate a Session v1 ingest payload."""
    now = sent_at or utc_now()
    eff_updated = updated_at or now
    if letter_id is None:
        if "/" in project:
            proj_slug = project.split("/", 1)[1]
        else:
            proj_slug = project
        lid = build_letter_id(factory, proj_slug, folder, host_id=host_id)
    else:
        lid = letter_id

    fields = list(INBOX_DEFAULT_FIELDS if selected_fields is None else selected_fields)
    raw_title_valid = (
        isinstance(title, str)
        and _is_single_line_str(title)
        and len(title.strip()) <= MAX_TASK_TITLE_CHARS
    )
    sanitized_title = _sanitize_value(title, forbidden_roots=forbidden_roots, secrets=secrets) if title is not None else None
    if isinstance(sanitized_title, str):
        sanitized_title = sanitized_title.strip() or None
        if raw_title_valid and sanitized_title is not None and len(sanitized_title) > MAX_TASK_TITLE_CHARS:
            sanitized_title = derive_task_title(sanitized_title, fallback=task_id)
    sanitized_goal = _sanitize_value(goal, forbidden_roots=forbidden_roots, secrets=secrets) if goal is not None else None
    sanitized_reason = _sanitize_value(reason, forbidden_roots=forbidden_roots, secrets=secrets) if reason is not None else None
    sanitized_questions = [
        cleaned
        for q in (questions or [])
        if (cleaned := _sanitize_value(str(q), forbidden_roots=forbidden_roots, secrets=secrets).strip())
    ]

    if notify_hint is None or notify_key is None:
        comp_hint, comp_key = compute_session_notify(
            letter_id=lid,
            display_state=display_state,
            stage=stage,
            status=status,
            checkpoint=checkpoint,
            outcome=outcome,
            reason=sanitized_reason,
            questions=sanitized_questions,
        )
        eff_hint = notify_hint or comp_hint
        eff_key = notify_key or comp_key
    else:
        eff_hint = notify_hint
        eff_key = notify_key

    payload: dict[str, Any] = {
        "contract_version": INBOX_CONTRACT_VERSION,
        "kind": "session",
        "letter_id": lid,
        "recipient": recipient,
        "factory": factory,
        "project": project,
        "task_id": task_id,
        "folder": folder,
        "seq": seq,
        "sent_at": now,
        "status": status,
        "stage": stage,
        "display_state": display_state,
        "updated_at": eff_updated,
        "created_at": created_at,
        "last_activity_at": last_activity_at,
        "final_report_status": final_report_status,
        "final_report_revision": final_report_revision,
        "notify_hint": eff_hint,
        "notify_key": eff_key,
        "attachments_mode": attachments_mode,
    }

    prepared_screenshots: dict[str, Any] | None = None
    if screenshots is not None:
        shots_copy = (
            _strip_session_screenshots(screenshots)
            if attachments_mode == "none" and isinstance(screenshots, dict)
            else copy.deepcopy(screenshots)
        )
        prepared_screenshots = _sanitize_value(
            shots_copy,
            path="screenshots",
            forbidden_roots=forbidden_roots,
            secrets=secrets,
            skip_path_patterns=(_SESSION_SCREENSHOT_BASE64_PATH_RE,),
        )

    optional_values: dict[str, Any] = {
        "title": sanitized_title,
        "goal": sanitized_goal,
        "reason": sanitized_reason,
        "progress": _sanitize_value(copy.deepcopy(progress), forbidden_roots=forbidden_roots, secrets=secrets)
        if progress is not None
        else None,
        "questions": sanitized_questions,
        "qa": _sanitize_value(copy.deepcopy(qa), forbidden_roots=forbidden_roots, secrets=secrets)
        if qa is not None
        else None,
        "summary": _sanitize_value(summary, forbidden_roots=forbidden_roots, secrets=secrets)
        if summary is not None
        else None,
        "spec": _sanitize_value(copy.deepcopy(spec), forbidden_roots=forbidden_roots, secrets=secrets)
        if spec is not None
        else None,
        "run_config": _sanitize_value(copy.deepcopy(run_config), forbidden_roots=forbidden_roots, secrets=secrets)
        if run_config is not None
        else None,
        "commits": _sanitize_value(copy.deepcopy(commits), forbidden_roots=forbidden_roots, secrets=secrets)
        if commits is not None
        else None,
        "checks": _sanitize_value(copy.deepcopy(checks), forbidden_roots=forbidden_roots, secrets=secrets)
        if checks is not None
        else None,
        "screenshots": prepared_screenshots,
        "integration": _sanitize_value(copy.deepcopy(integration), forbidden_roots=forbidden_roots, secrets=secrets)
        if integration is not None
        else None,
        "stats": _sanitize_value(copy.deepcopy(stats), forbidden_roots=forbidden_roots, secrets=secrets)
        if stats is not None
        else None,
    }

    for field in fields:
        if field in optional_values:
            payload[field] = optional_values[field]

    errors = validate_session_payload(
        payload,
        allowed_fields=fields,
        forbidden_roots=forbidden_roots,
        secrets=secrets,
    )
    if errors:
        raise RunweldError("invalid-inbox-payload", "; ".join(errors))
    return payload


def _strip_report_attachments(report: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a ready final-report.json with screenshot bytes stripped to valid `unavailable` entries."""
    out = copy.deepcopy(report)
    sections = out.get("sections")
    if isinstance(sections, list):
        for sec in sections:
            if isinstance(sec, dict) and sec.get("id") == "screenshots" and isinstance(sec.get("items"), list):
                for item in sec["items"]:
                    if isinstance(item, dict) and item.get("status") == "available":
                        item["status"] = "unavailable"
                        item["unavailable_reason"] = "Omitted by Inbox policy (attachments = none)"
                        item["mime_type"] = None
                        item["size_bytes"] = None
                        item["sha256"] = None
                        item["data_base64"] = None
    return out


def validate_final_report_envelope(
    envelope: Any,
    *,
    expected_facts: dict[str, Any] | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Strictly validate a Final Report v1 ingest envelope and its embedded final-report.json."""
    if not isinstance(envelope, dict):
        return ["envelope: must be a JSON object"]

    errors: list[str] = []
    allowed = set(INBOX_FINAL_REPORT_ENVELOPE_FIELDS)
    for req in INBOX_FINAL_REPORT_ENVELOPE_FIELDS:
        if req not in envelope:
            errors.append(f"envelope: missing required field {req!r}")
    for extra in sorted(set(envelope.keys()) - allowed):
        errors.append(f"envelope: unexpected field {extra!r}")
    if errors:
        return errors

    if not _is_int(envelope["contract_version"]) or envelope["contract_version"] != INBOX_CONTRACT_VERSION:
        errors.append(
            f"contract_version: expected integer {INBOX_CONTRACT_VERSION}, got {envelope['contract_version']!r}"
        )
    if envelope["kind"] != "final_report":
        errors.append(f"kind: expected 'final_report', got {envelope['kind']!r}")

    for field in ("letter_id", "recipient", "factory", "project", "task_id", "folder", "notify_key"):
        if not _is_nonempty_str(envelope[field]):
            errors.append(f"{field}: must be a non-empty string")

    if _is_nonempty_str(envelope["project"]) and _is_nonempty_str(envelope["factory"]):
        if "/" not in envelope["project"] or not envelope["project"].startswith(f"{envelope['factory']}/"):
            errors.append("project: must have format `<factory>/<slug>` matching `factory`")
    if _is_nonempty_str(envelope["project"]) and _is_nonempty_str(envelope["folder"]):
        lid_err = _validate_letter_id_matches(envelope["letter_id"], envelope["project"], envelope["folder"])
        if lid_err:
            errors.append(lid_err)

    if not _is_int(envelope["seq"]) or envelope["seq"] < 1:
        errors.append(f"seq: must be an integer >= 1, got {envelope['seq']!r}")
    if not _is_iso_utc(envelope["sent_at"]):
        errors.append("sent_at: must be an ISO-8601 UTC timestamp")
    if envelope["attachments_mode"] not in INBOX_ATTACHMENT_MODES:
        errors.append(
            f"attachments_mode: must be one of {INBOX_ATTACHMENT_MODES}, got {envelope['attachments_mode']!r}"
        )
    if envelope["notify_hint"] != "final_report_ready":
        errors.append(f"notify_hint: expected 'final_report_ready', got {envelope['notify_hint']!r}")

    report = envelope["final_report"]
    if not isinstance(report, dict):
        errors.append("final_report: must be an object")
    else:
        if report.get("status") != "ready":
            errors.append(f"final_report.status: must be 'ready' for Inbox publication, got {report.get('status')!r}")
        report_errors = validate_final_report(
            report,
            expected_facts=expected_facts,
            expected_task_id=envelope["task_id"] if _is_nonempty_str(envelope["task_id"]) else None,
            expected_project=envelope["project"] if _is_nonempty_str(envelope["project"]) else None,
            forbidden_roots=forbidden_roots,
            secrets=secrets,
        )
        errors.extend(f"final_report.{err}" for err in report_errors)

        if envelope["attachments_mode"] == "none" and isinstance(report.get("sections"), list):
            for sec in report["sections"]:
                if isinstance(sec, dict) and sec.get("id") == "screenshots" and isinstance(sec.get("items"), list):
                    for idx, item in enumerate(sec["items"]):
                        if isinstance(item, dict) and (
                            item.get("status") == "available" or item.get("data_base64") is not None
                        ):
                            errors.append(
                                f"final_report.sections.screenshots[{idx}]: inline image bytes must be stripped when attachments_mode is 'none'"
                            )

    # Check envelope metadata & secret leaks across the whole payload (skip base64 bytes).
    env_meta = {k: v for k, v in envelope.items() if k != "final_report"}
    errors.extend(
        _check_payload_safety_recursive(
            env_meta,
            path="",
            forbidden_roots=forbidden_roots,
            secrets=secrets,
            check_forbidden_keys=True,
        )
    )
    if secrets:
        errors.extend(
            _check_payload_safety_recursive(
                report,
                path="final_report",
                forbidden_roots=forbidden_roots,
                secrets=secrets,
                skip_path_patterns=(_FINAL_REPORT_SCREENSHOT_BASE64_PATH_RE,),
                check_forbidden_keys=False,
            )
        )
    return errors


def build_final_report_envelope(
    *,
    factory: str,
    project: str,
    task_id: str,
    folder: str,
    recipient: str,
    seq: int,
    final_report: dict[str, Any],
    expected_facts: dict[str, Any] | None = None,
    attachments: str = INBOX_DEFAULT_ATTACHMENTS,
    sent_at: str | None = None,
    letter_id: str | None = None,
    host_id: str | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Wrap a validated `ready` Final Report v1 document into an Inbox v1 envelope."""
    if attachments not in INBOX_ATTACHMENT_MODES:
        raise RunweldError(
            "invalid-inbox-payload",
            f"unsupported attachments mode {attachments!r} (expected {' | '.join(INBOX_ATTACHMENT_MODES)})",
        )
    if not isinstance(final_report, dict) or final_report.get("status") != "ready":
        raise RunweldError(
            "invalid-inbox-payload",
            f"Final Report must have status 'ready' before Inbox publication (got {final_report.get('status') if isinstance(final_report, dict) else type(final_report).__name__!r})",
        )

    if letter_id is None:
        proj_slug = project.split("/", 1)[1] if "/" in project else project
        lid = build_letter_id(factory, proj_slug, folder, host_id=host_id)
    else:
        lid = letter_id

    report_copy = _strip_report_attachments(final_report) if attachments == "none" else copy.deepcopy(final_report)
    notify_hint, notify_key = compute_final_report_notify(
        letter_id=lid,
        generated_at=str(report_copy.get("generated_at") or ""),
    )

    envelope: dict[str, Any] = {
        "contract_version": INBOX_CONTRACT_VERSION,
        "kind": "final_report",
        "letter_id": lid,
        "recipient": recipient,
        "factory": factory,
        "project": project,
        "task_id": task_id,
        "folder": folder,
        "seq": seq,
        "sent_at": sent_at or utc_now(),
        "attachments_mode": attachments,
        "notify_hint": notify_hint,
        "notify_key": notify_key,
        "final_report": report_copy,
    }

    errors = validate_final_report_envelope(
        envelope,
        expected_facts=expected_facts,
        forbidden_roots=forbidden_roots,
        secrets=secrets,
    )
    if errors:
        raise RunweldError("invalid-inbox-payload", "; ".join(errors))
    return envelope


def inbox_contract_schema() -> dict[str, Any]:
    """Return the complete machine-readable offline contract descriptor for Runweld Inbox Ingest v1."""
    return {
        "contract_version": INBOX_CONTRACT_VERSION,
        "direction": "one-way-push",
        "transport": {
            "non_loopback_scheme": "https",
            "loopback_http_hosts": sorted(INBOX_LOOPBACK_HOSTS),
            "forbids_url_credentials": True,
            "forbids_url_query_and_fragment": True,
            "redirects": "disabled",
            "auth": {
                "header": "Authorization",
                "scheme": "Bearer",
            },
            "headers": {
                INBOX_HEADER_CONTRACT_VERSION: str(INBOX_CONTRACT_VERSION),
                INBOX_HEADER_DELIVERY_ID: "<per-delivery-trace-id>",
            },
        },
        "letter_id": {
            "format": "<factory>/<project>:<YYYY-MM-DD>-<task_id>",
            "host_scoped_format": "<host_id>@<factory>/<project>:<YYYY-MM-DD>-<task_id>",
            "host_id_pattern": INBOX_HOST_ID_RE.pattern,
            "percent_encoding": "RFC 3986 single path segment (`urllib.parse.quote(letter_id, safe='')` so `@` -> `%40`, `/` -> `%2F`, and `:` -> `%3A`)",
        },
        "endpoints": {
            "session": {
                "method": "PUT",
                "path": "/v1/ingest/tasks/<encoded_letter_id>/session",
                "idempotent": True,
            },
            "final_report": {
                "method": "PUT",
                "path": "/v1/ingest/tasks/<encoded_letter_id>/final-report",
                "idempotent": True,
            },
            "ping": {
                "method": "GET",
                "path": "/v1/ingest/ping",
                "read_only": True,
                "authenticated": True,
            },
            "host_pair": {
                "method": "POST",
                "path": "/v1/hosts/pair",
                "authenticated": False,
            },
            "host_factories": {
                "method": "PUT",
                "path": "/v1/hosts/factories",
                "authenticated": True,
                "idempotent": True,
            },
            "host_disconnect": {
                "method": "POST",
                "path": "/v1/hosts/disconnect",
                "authenticated": True,
            },
        },
        "session_envelope_fields": list(INBOX_SESSION_ENVELOPE_FIELDS),
        "session_optional_envelope_fields": list(INBOX_SESSION_OPTIONAL_ENVELOPE_FIELDS),
        "session_attachments_mode": {
            "optional": True,
            "type": "string",
            "enum": list(INBOX_ATTACHMENT_MODES),
            "default": INBOX_DEFAULT_ATTACHMENTS,
            "description": (
                "Optional top-level Session field indicating whether inline screenshot bytes are included ('inline') "
                "or stripped to schema-valid unavailable entries ('none'). Omitted by legacy v1 payloads."
            ),
        },
        "session_title": {
            "optional": True,
            "type": ["string", "null"],
            "single_line": True,
            "max_chars": MAX_TASK_TITLE_CHARS,
            "description": (
                f"Short single-line task title (at most {MAX_TASK_TITLE_CHARS} characters). "
                "Omitted when title is excluded from [inbox].fields."
            ),
        },
        "session_progress": {
            "optional": True,
            "description": "Omitted when progress is excluded from [inbox].fields.",
            "rounds": {
                "type": "integer",
                "minimum": 0,
                "description": "Integer count of follow-up rounds (preserved for v1 backward compatibility).",
            },
            "round_items": {
                "optional": True,
                "type": "array",
                "description": "Structured follow-up round records matching Final Report rounds.",
                "items": {
                    "type": "object",
                    "required": ["id", "source", "status", "summary"],
                    "additionalProperties": False,
                    "properties": {
                        "id": {"type": "integer", "minimum": 1},
                        "source": {"type": "string", "non_empty": True},
                        "status": {"type": "string", "non_empty": True},
                        "summary": {"type": "string", "non_empty": True},
                    },
                },
            },
            "phases": {
                "optional": True,
                "type": "array",
                "minItems": 1,
                "description": (
                    "Complete snapshot in plan order. Omitted for empty, incomplete or invalid plan graphs. "
                    "Phase IDs are unique and the graph is acyclic. When present, phases_total is the array size, "
                    "phases_done counts done items, and current_phase gives the first unfinished item's ID as n, "
                    "title and status, or null when all phases are done."
                ),
                "items": {
                    "type": "object",
                    "required": list(_SESSION_PHASE_FIELDS),
                    "additionalProperties": False,
                    "properties": {
                        "id": {"type": "integer", "minimum": 1, "description": "Phase number (n) from the plan."},
                        "title": {"type": "string", "description": "Sanitized phase title."},
                        "status": {"type": "string", "description": "Recorded phase status."},
                        "waits": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1},
                            "uniqueItems": True,
                            "description": (
                                "Direct prerequisite IDs in recorded order, including forward references. "
                                "An empty list identifies a root. Every ID must identify another phase in the snapshot."
                            ),
                        },
                        "summary": {
                            "optional": True,
                            "type": ["string", "null"],
                            "description": "Optional sanitized phase completion summary.",
                        },
                        "commits": {
                            "optional": True,
                            "type": "array",
                            "items": {"type": "string", "format": "git-sha"},
                            "description": "Optional recorded commit SHAs for this phase.",
                        },
                    },
                },
            },
        },
        "session_qa": {
            "optional": True,
            "nullable": True,
            "type": ["array", "null"],
            "stages": ["clarify", "prototype", "plan", "build (waiting blocker)", "judge (waiting question)"],
            "description": (
                "Stage Q&A and waiting product decision items ordered waiting-first then answered; "
                "null on non-applicable stages. Omitted when qa is excluded from [inbox].fields."
            ),
            "items": {
                "type": "object",
                "required": ["question", "status", "body"],
                "additionalProperties": False,
                "properties": {
                    "question": {"type": "string", "non_empty": True},
                    "status": {"type": "string", "enum": list(INBOX_QA_STATUSES)},
                    "body": {"type": ["string", "null"]},
                },
            },
        },
        "session_spec": {
            "optional": True,
            "nullable": True,
            "type": ["array", "null"],
            "stages": ["plan", "build", "review", "judge", "human-gate", "finish"],
            "description": (
                "Parsed task spec deltas on plan and later (null when no spec rules change or on earlier stages). "
                "Omitted when spec is excluded from [inbox].fields."
            ),
            "items": {
                "type": "object",
                "required": ["name", "kind", "body"],
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "non_empty": True},
                    "kind": {"type": "string", "enum": list(INBOX_SPEC_KINDS)},
                    "body": {"type": "string"},
                },
            },
        },
        "session_run_config": {
            "optional": True,
            "nullable": True,
            "type": ["object", "null"],
            "stages": ["plan", "build", "review", "judge", "human-gate", "finish"],
            "required": list(_RUN_CONFIG_FIELDS),
            "additionalProperties": False,
            "description": (
                "Effective task execution configuration on plan and later (null on earlier stages). "
                "Omitted when run_config is excluded from [inbox].fields."
            ),
            "properties": {
                "profile": {"type": ["string", "null"]},
                "build": {"type": ["string", "null"]},
                "review": {"type": ["string", "null"]},
                "judge": {"type": ["string", "null"]},
                "integration": {"type": ["string", "null"]},
                "max_rounds": {"type": ["integer", "null"], "minimum": 0},
            },
        },
        "session_commits": {
            "optional": True,
            "nullable": True,
            "type": ["array", "null"],
            "stages": ["human-gate", "finish (before final_report_status == 'ready')"],
            "description": (
                "Recorded commits with full sanitized per-file unified diffs matching Final Report commit objects. "
                "Emitted on human-gate and pre-ready finish; null otherwise. Omitted when commits is excluded from [inbox].fields."
            ),
        },
        "session_checks": {
            "optional": True,
            "nullable": True,
            "type": ["object", "null"],
            "stages": ["human-gate", "finish (before final_report_status == 'ready')"],
            "required": ["commands", "done_cases"],
            "additionalProperties": False,
            "description": (
                "Sanitized verification check commands and Done-case records matching Final Report checks. "
                "Emitted on human-gate and pre-ready finish; null otherwise. Omitted when checks is excluded from [inbox].fields."
            ),
        },
        "session_screenshots": {
            "optional": True,
            "nullable": True,
            "type": ["object", "null"],
            "stages": ["prototype (prototype only)", "human-gate (prototype and final)"],
            "required": ["items", "note"],
            "additionalProperties": False,
            "max_image_bytes": MAX_IMAGE_BYTES,
            "allowed_mime_types": list(ALLOWED_IMAGE_MIME_TYPES),
            "kinds": list(SCREENSHOT_KINDS),
            "note_max_chars": MAX_SCREENSHOTS_NOTE_CHARS,
            "description": (
                "Validated PNG/JPEG/WebP screenshots (up to 3 MiB) with kind 'prototype' or 'final'. "
                "Prototype stage includes prototype captures only; human-gate includes prototype and final captures; "
                "null on all other stages. Under attachments_mode='none', available items are stripped to schema-valid unavailable entries."
            ),
        },
        "allowed_fields": list(INBOX_ALLOWED_FIELDS),
        "default_fields": list(INBOX_DEFAULT_FIELDS),
        "final_report_envelope_fields": list(INBOX_FINAL_REPORT_ENVELOPE_FIELDS),
        "final_report": final_report_schema(),
        "attachments_modes": list(INBOX_ATTACHMENT_MODES),
        "default_attachments": INBOX_DEFAULT_ATTACHMENTS,
        "notify_hints": list(INBOX_NOTIFY_HINTS),
        "secret_isolation": {
            "host_config_path": "$RUNWELD_STATE_DIR/local/inbox.toml",
            "local_token_path": "$RUNWELD_STATE_DIR/local/<factory>/inbox.toml",
            "local_token_mode": "0600",
            "forbidden_config_keys": sorted(INBOX_FORBIDDEN_SECRET_KEYS),
        },
        "forbidden_data": {
            "forbids_raw_api_state": True,
            "forbids_local_paths": True,
            "forbids_shell_commands": True,
            "shell_commands_exceptions": [
                "checks.commands",
                "checks.commands[*].command",
            ],
            "forbids_logs": True,
            "forbids_process_ids": True,
            "forbids_hc_terminals": True,
            "forbids_secrets": True,
        },
    }
