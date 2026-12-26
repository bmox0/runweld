"""Portable Final Report contract, schema descriptor, validator, and assembler (Layer 0)."""

from __future__ import annotations

import base64
import binascii
import copy
import datetime
import hashlib
import re
from typing import Any
import urllib.parse

from runweld.core.phase_graph import phase_dependencies
from runweld.core.schema import FINISH_MODES, MAX_TASK_TITLE_CHARS
from runweld.errors import RunweldError

FINAL_REPORT_SCHEMA_VERSION = 1
FINAL_REPORT_FILENAME = "final-report.json"

FINAL_REPORT_STATUSES = ("pending", "running", "ready", "failed")
FINAL_REPORT_MODES = ("agent", "deterministic")

CANONICAL_SECTION_IDS = (
    "summary",
    "goal",
    "changes",
    "screenshots",
    "decisions_and_rounds",
    "checks",
    "limitations",
    "integration",
    "stats",
)

CANONICAL_SECTION_TITLES: dict[str, str] = {
    "summary": "Summary",
    "goal": "Original Goal",
    "changes": "Build Report",
    "screenshots": "Relevant Screenshots",
    "decisions_and_rounds": "Key Decisions & Follow-up Rounds",
    "checks": "Checks & Done Cases",
    "limitations": "Remaining Limitations",
    "integration": "Integration Outcome",
    "stats": "Run Statistics",
}

ALLOWED_IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp")
MAX_IMAGE_BYTES = 3 * 1024 * 1024  # 3 MiB
MAX_CAPTION_CHARS = 500
MAX_CHANGES_NARRATIVE_CHARS = 600
MAX_DECISIONS_NARRATIVE_CHARS = 400
MAX_LIMITATIONS_SUMMARY_CHARS = 400
MAX_SCREENSHOTS_NOTE_CHARS = 240

COMMIT_FILE_STATUSES = ("added", "modified", "deleted", "renamed", "copied", "type_changed")
COMMIT_FILE_FIELDS = ("path", "old_path", "status", "additions", "deletions", "binary", "patch")
_COMMIT_REQUIRED_FIELDS = ("sha", "subject", "phase_id")
_COMMIT_ALLOWED_FIELDS = (*_COMMIT_REQUIRED_FIELDS, "round_id", "files")

SCREENSHOT_FIELDS = (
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
)
SCREENSHOT_OPTIONAL_FIELDS = ("kind",)
SCREENSHOT_KINDS = ("final", "prototype")
SCREENSHOT_STATUSES = ("available", "unavailable")
COMMAND_STATUSES = ("passed", "failed", "not_run")
DONE_CASE_STATUSES = ("passed", "failed", "not_run", "not_reached")
LIMITATION_KINDS = ("unreached_case", "deferred_item", "missing_evidence", "caveat")
REPORTER_CAVEAT_KINDS = ("caveat", "missing_evidence")
INTEGRATION_OUTCOMES = ("merged", "completed", "cancelled")
CLEANUP_STATUSES = ("completed", "pending", "not_applicable", "unknown")

TOP_LEVEL_FIELDS = (
    "schema_version",
    "task_id",
    "project",
    "status",
    "revision",
    "generated_at",
    "mode",
    "error",
    "recorded_facts",
    "sections",
)

RECORDED_FACTS_FIELDS = (
    "goal",
    "phases",
    "commits",
    "decisions",
    "rounds",
    "commands",
    "done_cases",
    "limitations",
    "integration",
    "stats",
)

_PHASE_FIELDS = ("id", "title", "status", "summary", "commits")

NARRATIVE_FIELDS = (
    "summary",
    "scope_note",
    "changes_narrative",
    "screenshots",
    "screenshots_note",
    "decisions_and_rounds_narrative",
    "limitations_summary",
    "caveats",
)

HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_HEX_SHA_RE = HEX_SHA_RE
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# Patterns matching machine-local paths while avoiding false positives on URLs or repo-relative paths.
_FILE_URI_RE = re.compile(r"file://[^\s\"'<>)\]]+", re.IGNORECASE)
_POSIX_LOCAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.])"
    r"/(?:Users|home|private|tmp|var|opt|etc|root|Volumes|mnt|srv|Library|Applications|System|usr)"
    r"/[^\s\"'<>)\]]*"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./])~/[^\s\"'<>)\]]*")
_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>)\]]+")
_WINDOWS_UNC_PATH_RE = re.compile(r"(?<!\\)\\\\[A-Za-z0-9_.-]+\\[^\s\"'<>)\]]+")

_BEARER_HEADER_RE = re.compile(r"(Authorization\s*:\s*Bearer\s+)(\S+)", re.IGNORECASE)
_BEARER_TOKEN_RE = re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
)

_MARKDOWN_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_BULLET_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+•]\s+|\d+[.)]\s+)")


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_single_line_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip()) and "\n" not in val and "\r" not in val and "\0" not in val


def _validate_optional_title(value: Any, *, path: str) -> list[str]:
    if not _is_single_line_str(value):
        return [f"{path}: must be a non-empty single-line string of at most {MAX_TASK_TITLE_CHARS} characters"]
    assert isinstance(value, str)
    cleaned = value.strip()
    if len(cleaned) > MAX_TASK_TITLE_CHARS:
        return [f"{path}: exceeds {MAX_TASK_TITLE_CHARS} character limit (got {len(cleaned)})"]
    return []


def validate_concise_text(
    value: Any,
    *,
    path: str,
    max_chars: int,
    nullable: bool,
    check_headings: bool,
    unit: str = "single paragraph",
) -> list[str]:
    if value is None:
        if nullable:
            return []
        return [f"{path}: must be a non-empty {unit} string"]
    if not isinstance(value, str) or not value.strip():
        return [f"{path}: must be a non-empty {unit} string{' or null' if nullable else ''}"]
    errors: list[str] = []
    if "\n" in value or "\r" in value or "\0" in value:
        errors.append(f"{path}: must be a {unit} without newlines")
    if check_headings and _MARKDOWN_HEADING_RE.match(value):
        errors.append(f"{path}: must not contain markdown headings")
    if _BULLET_LIST_PREFIX_RE.match(value) or "•" in value:
        errors.append(f"{path}: must not contain bullet or numbered lists")
    if len(value) > max_chars:
        errors.append(f"{path}: exceeds {max_chars} character limit (got {len(value)})")
    return errors


_validate_concise_text = validate_concise_text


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


def _check_exact_keys(
    obj: dict[str, Any],
    allowed: tuple[str, ...] | set[str],
    *,
    path: str,
    required: tuple[str, ...] | set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    allowed_set = set(allowed)
    required_set = allowed_set if required is None else set(required)
    for k in sorted(set(obj.keys()) - allowed_set):
        errors.append(f"{path}: unexpected field {k!r}")
    for k in sorted(required_set - set(obj.keys())):
        errors.append(f"{path}: missing required field {k!r}")
    return errors


def find_local_paths(
    text: str,
    *,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return any machine-local path substrings detected in `text`."""
    if not isinstance(text, str) or not text:
        return []
    found: list[str] = []
    for root in forbidden_roots or ():
        clean = str(root).strip().rstrip("/\\")
        if clean and len(clean) >= 2 and clean in text and clean not in found:
            found.append(clean)
    for pattern in (
        _FILE_URI_RE,
        _POSIX_LOCAL_PATH_RE,
        _TILDE_PATH_RE,
        _WINDOWS_DRIVE_PATH_RE,
        _WINDOWS_UNC_PATH_RE,
    ):
        for match in pattern.finditer(text):
            token = match.group(0)
            if token not in found:
                found.append(token)
    return found


def sanitize_text(
    text: str,
    *,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Remove machine-local path prefixes from `text`, preserving language and meaning."""
    if not isinstance(text, str) or not text:
        return ""
    out = text
    # Strip explicit forbidden roots longest-first so nested paths become relative or redacted cleanly.
    roots = sorted(
        {str(r).strip().rstrip("/\\") for r in (forbidden_roots or ()) if str(r).strip()},
        key=len,
        reverse=True,
    )
    for root in roots:
        if len(root) < 2:
            continue
        out = out.replace(root + "/", "")
        out = out.replace(root + "\\", "")
        out = out.replace(root, "[local-path]")

    for pattern in (
        _FILE_URI_RE,
        _POSIX_LOCAL_PATH_RE,
        _TILDE_PATH_RE,
        _WINDOWS_DRIVE_PATH_RE,
        _WINDOWS_UNC_PATH_RE,
    ):
        out = pattern.sub("[local-path]", out)
    return out


def redact_report_secrets(text: Any, *secrets: str | None) -> str:
    """Scrub explicit secrets, bearer tokens, and PEM private key blocks from report text or diffs."""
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
    out = _PRIVATE_KEY_BLOCK_RE.sub("[redacted-private-key]", out)
    out = _BEARER_HEADER_RE.sub(r"\1[redacted]", out)
    out = _BEARER_TOKEN_RE.sub(r"\1[redacted]", out)
    return out


def find_report_secrets(
    text: str,
    *,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return non-leaking diagnostic reasons for any secret patterns detected in `text`."""
    if not isinstance(text, str) or not text:
        return []
    reasons: list[str] = []
    for sec in secrets or ():
        if not isinstance(sec, str):
            continue
        clean = sec.strip()
        if not clean:
            continue
        encoded = urllib.parse.quote(clean, safe="")
        if clean in text or (encoded != clean and encoded in text):
            reasons.append("forbidden local secret")
            break
    if _PRIVATE_KEY_BLOCK_RE.search(text):
        reasons.append("forbidden PEM private key block")
    has_bearer = any(
        match.group(2).strip("\"'`.,;:()") != "[redacted]"
        for match in _BEARER_HEADER_RE.finditer(text)
    )
    if not has_bearer and _BEARER_TOKEN_RE.search(text):
        has_bearer = True
    if has_bearer:
        reasons.append("forbidden bearer token")
    return reasons


def _check_no_secrets_recursive(
    value: Any,
    *,
    path: str,
    secrets: list[str] | tuple[str, ...] | None = None,
    skip_keys: frozenset[str] = frozenset({"data_base64"}),
) -> list[str]:
    errors: list[str] = []
    if isinstance(value, str):
        for reason in find_report_secrets(value, secrets=secrets):
            errors.append(f"{path or 'document'}: contains {reason}")
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                for reason in find_report_secrets(k, secrets=secrets):
                    errors.append(f"{path or 'document'}: key contains {reason}")
            if k in skip_keys:
                continue
            errors.extend(
                _check_no_secrets_recursive(
                    v,
                    path=f"{path}.{k}" if path else str(k),
                    secrets=secrets,
                    skip_keys=skip_keys,
                )
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            errors.extend(
                _check_no_secrets_recursive(
                    item,
                    path=f"{path}[{idx}]",
                    secrets=secrets,
                    skip_keys=skip_keys,
                )
            )
    return errors


def detect_image_mime(raw: bytes) -> str | None:
    """Inspect magic bytes to detect PNG, JPEG, or WebP MIME type."""
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _check_no_local_paths_recursive(
    value: Any,
    *,
    path: str,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    skip_keys: frozenset[str] = frozenset({"data_base64"}),
) -> list[str]:
    errors: list[str] = []
    if isinstance(value, str):
        hits = find_local_paths(value, forbidden_roots=forbidden_roots)
        if hits:
            errors.append(f"{path}: contains forbidden local path ({hits[0]!r})")
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                khits = find_local_paths(k, forbidden_roots=forbidden_roots)
                if khits:
                    errors.append(f"{path}.{k}: key contains forbidden local path ({khits[0]!r})")
            if k in skip_keys:
                continue
            errors.extend(
                _check_no_local_paths_recursive(
                    v,
                    path=f"{path}.{k}" if path else str(k),
                    forbidden_roots=forbidden_roots,
                    skip_keys=skip_keys,
                )
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            errors.extend(
                _check_no_local_paths_recursive(
                    item,
                    path=f"{path}[{idx}]",
                    forbidden_roots=forbidden_roots,
                    skip_keys=skip_keys,
                )
            )
    return errors


def validate_screenshot_entry(
    item: Any,
    *,
    path: str = "screenshot",
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Validate a single screenshot entry against the inline-screenshots contract."""
    if not isinstance(item, dict):
        return [f"{path}: must be an object"]

    errors = _check_exact_keys(
        item,
        (*SCREENSHOT_FIELDS, *SCREENSHOT_OPTIONAL_FIELDS),
        required=SCREENSHOT_FIELDS,
        path=path,
    )
    if errors:
        return errors

    if "kind" in item:
        kind = item["kind"]
        if not isinstance(kind, str) or kind not in SCREENSHOT_KINDS:
            errors.append(f"{path}.kind: must be one of {SCREENSHOT_KINDS}, got {kind!r}")

    if not _is_nonempty_str(item["id"]):
        errors.append(f"{path}.id: must be a non-empty string")
    if not _is_nonempty_str(item["name"]):
        errors.append(f"{path}.name: must be a non-empty string")

    caption = item["caption"]
    if not isinstance(caption, str):
        errors.append(f"{path}.caption: must be a string")
    elif len(caption) > MAX_CAPTION_CHARS:
        errors.append(f"{path}.caption: exceeds {MAX_CAPTION_CHARS} character limit (got {len(caption)})")

    if item["source_case"] is not None and not _is_nonempty_str(item["source_case"]):
        errors.append(f"{path}.source_case: must be a non-empty string or null")

    status = item["status"]
    if status not in SCREENSHOT_STATUSES:
        errors.append(f"{path}.status: must be one of {SCREENSHOT_STATUSES}, got {status!r}")
        return errors

    if status == "available":
        if item["unavailable_reason"] is not None:
            errors.append(f"{path}.unavailable_reason: must be null when status is 'available'")

        mime_type = item["mime_type"]
        if mime_type not in ALLOWED_IMAGE_MIME_TYPES:
            errors.append(
                f"{path}.mime_type: must be one of {ALLOWED_IMAGE_MIME_TYPES}, got {mime_type!r}"
            )

        size_bytes = item["size_bytes"]
        if not _is_int(size_bytes) or size_bytes < 1:
            errors.append(f"{path}.size_bytes: must be a positive integer")
        elif size_bytes > MAX_IMAGE_BYTES:
            errors.append(
                f"{path}.size_bytes: exceeds 3 MiB limit ({MAX_IMAGE_BYTES} bytes), got {size_bytes}"
            )

        sha256 = item["sha256"]
        if not isinstance(sha256, str) or not _SHA256_RE.match(sha256):
            errors.append(f"{path}.sha256: must be a 64-character lowercase hex SHA-256 digest")

        b64 = item["data_base64"]
        if not isinstance(b64, str) or not b64 or any(c.isspace() for c in b64):
            errors.append(f"{path}.data_base64: must be a non-empty base64 string without whitespace")
        else:
            try:
                raw = base64.b64decode(b64.encode("ascii"), validate=True)
            except (UnicodeEncodeError, binascii.Error, ValueError):
                errors.append(f"{path}.data_base64: malformed base64 payload")
            else:
                if len(raw) == 0:
                    errors.append(f"{path}.data_base64: decoded image payload is empty")
                elif len(raw) > MAX_IMAGE_BYTES:
                    errors.append(
                        f"{path}.data_base64: decoded payload exceeds 3 MiB limit ({MAX_IMAGE_BYTES} bytes, got {len(raw)})"
                    )
                if _is_int(size_bytes) and len(raw) != size_bytes:
                    errors.append(
                        f"{path}.size_bytes: declared {size_bytes} does not match decoded length {len(raw)}"
                    )
                actual_sha = hashlib.sha256(raw).hexdigest()
                if isinstance(sha256, str) and _SHA256_RE.match(sha256) and actual_sha != sha256:
                    errors.append(
                        f"{path}.sha256: declared digest {sha256} does not match decoded bytes {actual_sha}"
                    )
                actual_mime = detect_image_mime(raw)
                if actual_mime is None:
                    errors.append(f"{path}.mime_type: decoded bytes are not a valid PNG, JPEG, or WebP image")
                elif mime_type in ALLOWED_IMAGE_MIME_TYPES and actual_mime != mime_type:
                    errors.append(
                        f"{path}.mime_type: declared {mime_type!r} does not match detected image type {actual_mime!r}"
                    )
    else:  # unavailable
        if not _is_nonempty_str(item["unavailable_reason"]):
            errors.append(f"{path}.unavailable_reason: required non-empty string when status is 'unavailable'")
        for payload_field in ("mime_type", "size_bytes", "sha256", "data_base64"):
            if item[payload_field] is not None:
                errors.append(
                    f"{path}.{payload_field}: must be null when screenshot status is 'unavailable'"
                )

    errors.extend(_check_no_local_paths_recursive(item, path=path, forbidden_roots=forbidden_roots))
    return errors


def _validate_phases(phases: Any, *, path: str) -> list[str]:
    if not isinstance(phases, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    if any(isinstance(phase, dict) and "waits" in phase for phase in phases):
        _, graph_error = phase_dependencies(phases, path=path)
        if graph_error:
            errors.append(graph_error)
    for idx, p in enumerate(phases):
        pp = f"{path}[{idx}]"
        if not isinstance(p, dict):
            errors.append(f"{pp}: must be an object")
            continue
        errors.extend(_check_exact_keys(p, (*_PHASE_FIELDS, "waits"), required=_PHASE_FIELDS, path=pp))
        if not _is_int(p.get("id")) or p["id"] < 1:
            errors.append(f"{pp}.id: must be an integer >= 1")
        if not _is_nonempty_str(p.get("title")):
            errors.append(f"{pp}.title: must be a non-empty string")
        if not _is_nonempty_str(p.get("status")):
            errors.append(f"{pp}.status: must be a non-empty string")
        if p.get("summary") is not None and not isinstance(p.get("summary"), str):
            errors.append(f"{pp}.summary: must be a string or null")
        commits = p.get("commits")
        if not isinstance(commits, list):
            errors.append(f"{pp}.commits: must be a list of commit SHAs")
        else:
            for cidx, sha in enumerate(commits):
                if not isinstance(sha, str) or not _HEX_SHA_RE.match(sha):
                    errors.append(f"{pp}.commits[{cidx}]: invalid commit SHA {sha!r}")
    return errors


def _validate_commit_files(files: Any, *, path: str) -> list[str]:
    if not isinstance(files, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, f in enumerate(files):
        fp = f"{path}[{idx}]"
        if not isinstance(f, dict):
            errors.append(f"{fp}: must be an object")
            continue
        key_errors = _check_exact_keys(f, COMMIT_FILE_FIELDS, path=fp)
        if key_errors:
            errors.extend(key_errors)
            continue
        if not _is_nonempty_str(f["path"]):
            errors.append(f"{fp}.path: must be a non-empty string")
        status = f["status"]
        if status not in COMMIT_FILE_STATUSES:
            errors.append(f"{fp}.status: must be one of {COMMIT_FILE_STATUSES}, got {status!r}")
        old_path = f["old_path"]
        if status in ("renamed", "copied"):
            if not _is_nonempty_str(old_path):
                errors.append(f"{fp}.old_path: required non-empty string when status is {status!r}")
        elif old_path is not None:
            errors.append(f"{fp}.old_path: must be null when status is {status!r}")
        if not _is_int(f["additions"]) or f["additions"] < 0:
            errors.append(f"{fp}.additions: must be an integer >= 0")
        if not _is_int(f["deletions"]) or f["deletions"] < 0:
            errors.append(f"{fp}.deletions: must be an integer >= 0")
        binary = f["binary"]
        if not isinstance(binary, bool):
            errors.append(f"{fp}.binary: must be a boolean")
        else:
            patch = f["patch"]
            if binary:
                if patch is not None:
                    errors.append(f"{fp}.patch: must be null when binary is true")
            else:
                if not isinstance(patch, str):
                    errors.append(f"{fp}.patch: must be a string when binary is false")
    return errors


def validate_commits(commits: Any, *, path: str = "commits") -> list[str]:
    if not isinstance(commits, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, c in enumerate(commits):
        cp = f"{path}[{idx}]"
        if not isinstance(c, dict):
            errors.append(f"{cp}: must be an object")
            continue
        errors.extend(_check_exact_keys(c, _COMMIT_ALLOWED_FIELDS, required=_COMMIT_REQUIRED_FIELDS, path=cp))
        if not isinstance(c.get("sha"), str) or not _HEX_SHA_RE.match(c["sha"]):
            errors.append(f"{cp}.sha: invalid commit SHA {c.get('sha')!r}")
        if not _is_nonempty_str(c.get("subject")):
            errors.append(f"{cp}.subject: must be a non-empty string")
        if c.get("phase_id") is not None and (not _is_int(c.get("phase_id")) or c["phase_id"] < 1):
            errors.append(f"{cp}.phase_id: must be an integer >= 1 or null")
        if "round_id" in c and c["round_id"] is not None and (not _is_int(c["round_id"]) or c["round_id"] < 1):
            errors.append(f"{cp}.round_id: must be an integer >= 1 or null")
        if "files" in c:
            errors.extend(_validate_commit_files(c["files"], path=f"{cp}.files"))
    return errors


_validate_commits = validate_commits


def _validate_decisions(decisions: Any, *, path: str) -> list[str]:
    if not isinstance(decisions, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, d in enumerate(decisions):
        dp = f"{path}[{idx}]"
        if not isinstance(d, dict):
            errors.append(f"{dp}: must be an object")
            continue
        errors.extend(_check_exact_keys(d, ("question", "answer", "why", "source"), path=dp))
        if not _is_nonempty_str(d.get("question")):
            errors.append(f"{dp}.question: must be a non-empty string")
        if not _is_nonempty_str(d.get("answer")):
            errors.append(f"{dp}.answer: must be a non-empty string")
        if d.get("why") is not None and not isinstance(d.get("why"), str):
            errors.append(f"{dp}.why: must be a string or null")
        if d.get("source") is not None and not isinstance(d.get("source"), str):
            errors.append(f"{dp}.source: must be a string or null")
    return errors


def validate_rounds(rounds: Any, *, path: str = "rounds") -> list[str]:
    if not isinstance(rounds, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, r in enumerate(rounds):
        rp = f"{path}[{idx}]"
        if not isinstance(r, dict):
            errors.append(f"{rp}: must be an object")
            continue
        errors.extend(_check_exact_keys(r, ("id", "source", "status", "summary"), path=rp))
        if not _is_int(r.get("id")) or r["id"] < 1:
            errors.append(f"{rp}.id: must be an integer >= 1")
        if not _is_nonempty_str(r.get("source")):
            errors.append(f"{rp}.source: must be a non-empty string")
        if not _is_nonempty_str(r.get("status")):
            errors.append(f"{rp}.status: must be a non-empty string")
        if not _is_nonempty_str(r.get("summary")):
            errors.append(f"{rp}.summary: must be a non-empty string")
    return errors


_validate_rounds = validate_rounds


def validate_commands(commands: Any, *, path: str = "commands") -> list[str]:
    if not isinstance(commands, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, cmd in enumerate(commands):
        cp = f"{path}[{idx}]"
        if not isinstance(cmd, dict):
            errors.append(f"{cp}: must be an object")
            continue
        errors.extend(
            _check_exact_keys(
                cmd,
                ("command", "in_full", "in_required", "status", "exit_code", "detail"),
                path=cp,
            )
        )
        if not _is_nonempty_str(cmd.get("command")):
            errors.append(f"{cp}.command: must be a non-empty string")
        if not isinstance(cmd.get("in_full"), bool):
            errors.append(f"{cp}.in_full: must be a boolean")
        if not isinstance(cmd.get("in_required"), bool):
            errors.append(f"{cp}.in_required: must be a boolean")
        if cmd.get("status") not in COMMAND_STATUSES:
            errors.append(f"{cp}.status: must be one of {COMMAND_STATUSES}, got {cmd.get('status')!r}")
        if cmd.get("exit_code") is not None and not _is_int(cmd.get("exit_code")):
            errors.append(f"{cp}.exit_code: must be an integer or null")
        if cmd.get("detail") is not None and not isinstance(cmd.get("detail"), str):
            errors.append(f"{cp}.detail: must be a string or null")
    return errors


_validate_commands = validate_commands


def validate_done_cases(cases: Any, *, path: str = "done_cases") -> list[str]:
    if not isinstance(cases, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, dc in enumerate(cases):
        dp = f"{path}[{idx}]"
        if not isinstance(dc, dict):
            errors.append(f"{dp}: must be an object")
            continue
        errors.extend(
            _check_exact_keys(
                dc,
                ("id", "label", "status", "detail", "attachment_unavailable", "attachment_note"),
                path=dp,
            )
        )
        if not _is_nonempty_str(dc.get("id")):
            errors.append(f"{dp}.id: must be a non-empty string")
        if not _is_nonempty_str(dc.get("label")):
            errors.append(f"{dp}.label: must be a non-empty string")
        status = dc.get("status")
        if status not in DONE_CASE_STATUSES:
            errors.append(f"{dp}.status: must be one of {DONE_CASE_STATUSES}, got {status!r}")
        if dc.get("detail") is not None and not isinstance(dc.get("detail"), str):
            errors.append(f"{dp}.detail: must be a string or null")
        if status == "not_reached" and not _is_nonempty_str(dc.get("detail")):
            errors.append(f"{dp}.detail: required non-empty explanation when status is 'not_reached'")
        if not isinstance(dc.get("attachment_unavailable"), bool):
            errors.append(f"{dp}.attachment_unavailable: must be a boolean")
        if dc.get("attachment_note") is not None and not isinstance(dc.get("attachment_note"), str):
            errors.append(f"{dp}.attachment_note: must be a string or null")
    return errors


_validate_done_cases = validate_done_cases


def _validate_limitation_items(items: Any, *, path: str) -> list[str]:
    if not isinstance(items, list):
        return [f"{path}: must be a list"]
    errors: list[str] = []
    for idx, item in enumerate(items):
        ip = f"{path}[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{ip}: must be an object")
            continue
        errors.extend(_check_exact_keys(item, ("kind", "title", "detail", "source"), path=ip))
        if item.get("kind") not in LIMITATION_KINDS:
            errors.append(f"{ip}.kind: must be one of {LIMITATION_KINDS}, got {item.get('kind')!r}")
        if not _is_nonempty_str(item.get("title")):
            errors.append(f"{ip}.title: must be a non-empty string")
        if not _is_nonempty_str(item.get("detail")):
            errors.append(f"{ip}.detail: must be a non-empty string")
        if item.get("source") is not None and not isinstance(item.get("source"), str):
            errors.append(f"{ip}.source: must be a string or null")
    return errors


def _validate_integration_obj(integ: Any, *, path: str, include_section_meta: bool = False) -> list[str]:
    if not isinstance(integ, dict):
        return [f"{path}: must be an object"]
    base_keys = (
        "outcome",
        "at",
        "stage",
        "mode",
        "target",
        "branch",
        "merge_sha",
        "merge_sha_known",
        "request_url",
        "cleanup_status",
        "cleanup_pending",
        "by",
        "reason",
    )
    optional_keys = ("accepted_head", "replayed")
    required = ("id", "title", *base_keys) if include_section_meta else base_keys
    allowed = (*required, *optional_keys)
    errors = _check_exact_keys(integ, allowed, required=required, path=path)
    if errors:
        return errors

    outcome = integ["outcome"]
    if outcome not in INTEGRATION_OUTCOMES:
        errors.append(f"{path}.outcome: must be one of {INTEGRATION_OUTCOMES}, got {outcome!r}")
    if integ["at"] is not None and not _is_iso_utc(integ["at"]):
        errors.append(f"{path}.at: must be an ISO-8601 UTC timestamp or null")
    if not _is_nonempty_str(integ["stage"]):
        errors.append(f"{path}.stage: must be a non-empty string")
    if integ["branch"] is not None and not _is_nonempty_str(integ["branch"]):
        errors.append(f"{path}.branch: must be a non-empty string or null")
    if not isinstance(integ["merge_sha_known"], bool):
        errors.append(f"{path}.merge_sha_known: must be a boolean")
    if integ["merge_sha"] is not None:
        if not isinstance(integ["merge_sha"], str) or not _HEX_SHA_RE.match(integ["merge_sha"]):
            errors.append(f"{path}.merge_sha: must be a commit SHA or null")
        elif integ["merge_sha_known"] is False:
            errors.append(f"{path}.merge_sha_known: cannot be false when merge_sha is present")
    elif integ["merge_sha_known"] is True:
        errors.append(f"{path}.merge_sha: required when merge_sha_known is true")

    accepted_head = integ.get("accepted_head")
    has_valid_accepted_head = False
    if "accepted_head" in integ and accepted_head is not None:
        if not isinstance(accepted_head, str) or not _HEX_SHA_RE.match(accepted_head):
            errors.append(f"{path}.accepted_head: must be a commit SHA or null")
        else:
            has_valid_accepted_head = True

    if "replayed" in integ:
        replayed = integ["replayed"]
        if not isinstance(replayed, bool):
            errors.append(f"{path}.replayed: must be a boolean")
        elif replayed is True:
            if outcome != "merged":
                errors.append(f"{path}.replayed: cannot be true when outcome is {outcome!r}")
            if not has_valid_accepted_head:
                errors.append(f"{path}.accepted_head: required valid commit SHA when replayed is true")

    if integ["request_url"] is not None:
        if not isinstance(integ["request_url"], str) or not integ["request_url"].startswith(("http://", "https://")):
            errors.append(f"{path}.request_url: must be an http(s) URL or null")

    if integ["cleanup_status"] not in CLEANUP_STATUSES:
        errors.append(f"{path}.cleanup_status: must be one of {CLEANUP_STATUSES}, got {integ['cleanup_status']!r}")
    if not isinstance(integ["cleanup_pending"], list) or not all(_is_nonempty_str(x) for x in integ["cleanup_pending"]):
        errors.append(f"{path}.cleanup_pending: must be a list of non-empty strings")

    if outcome == "merged":
        if integ["mode"] not in FINISH_MODES:
            errors.append(f"{path}.mode: must be one of {FINISH_MODES} when outcome is 'merged'")
        if not _is_nonempty_str(integ["target"]):
            errors.append(f"{path}.target: required non-empty target branch when outcome is 'merged'")
    else:
        if integ["mode"] is not None:
            errors.append(f"{path}.mode: must be null when outcome is {outcome!r}")
        if integ["target"] is not None:
            errors.append(f"{path}.target: must be null when outcome is {outcome!r}")
        if integ["by"] is not None and not _is_nonempty_str(integ["by"]):
            errors.append(f"{path}.by: must be a non-empty string or null")
        if integ["reason"] is not None and not _is_nonempty_str(integ["reason"]):
            errors.append(f"{path}.reason: must be a non-empty string or null")
    return errors


def _validate_stats_obj(stats: Any, *, path: str, include_section_meta: bool = False) -> list[str]:
    if not isinstance(stats, dict):
        return [f"{path}: must be an object"]
    base_keys = ("elapsed_seconds", "agent_seconds", "tokens", "counts", "models")
    allowed = ("id", "title", *base_keys) if include_section_meta else base_keys
    errors = _check_exact_keys(stats, allowed, path=path)
    if errors:
        return errors

    if stats["elapsed_seconds"] is not None and (not _is_number(stats["elapsed_seconds"]) or stats["elapsed_seconds"] < 0):
        errors.append(f"{path}.elapsed_seconds: must be a number >= 0 or null")
    if not _is_number(stats["agent_seconds"]) or stats["agent_seconds"] < 0:
        errors.append(f"{path}.agent_seconds: must be a number >= 0")

    tokens = stats["tokens"]
    if not isinstance(tokens, dict):
        errors.append(f"{path}.tokens: must be an object")
    else:
        errors.extend(_check_exact_keys(tokens, ("input", "cached", "output", "total"), path=f"{path}.tokens"))
        for k in ("input", "cached", "output", "total"):
            if k in tokens and (not _is_int(tokens[k]) or tokens[k] < 0):
                errors.append(f"{path}.tokens.{k}: must be an integer >= 0")

    counts = stats["counts"]
    if not isinstance(counts, dict):
        errors.append(f"{path}.counts: must be an object")
    else:
        errors.extend(_check_exact_keys(counts, ("phases", "cycles", "rounds", "attempts"), path=f"{path}.counts"))
        for k in ("phases", "cycles", "rounds", "attempts"):
            if k in counts and (not _is_int(counts[k]) or counts[k] < 0):
                errors.append(f"{path}.counts.{k}: must be an integer >= 0")

    models = stats["models"]
    if not isinstance(models, list) or not all(_is_nonempty_str(m) for m in models):
        errors.append(f"{path}.models: must be a list of non-empty strings")
    return errors


def _validate_recorded_facts(facts: Any, *, path: str = "recorded_facts") -> list[str]:
    if not isinstance(facts, dict):
        return [f"{path}: must be an object"]
    errors = _check_exact_keys(
        facts,
        (*RECORDED_FACTS_FIELDS, "title"),
        required=RECORDED_FACTS_FIELDS,
        path=path,
    )
    if errors:
        return errors
    if "title" in facts:
        errors.extend(_validate_optional_title(facts["title"], path=f"{path}.title"))
    if not _is_nonempty_str(facts["goal"]):
        errors.append(f"{path}.goal: must be a non-empty string")
    errors.extend(_validate_phases(facts["phases"], path=f"{path}.phases"))
    errors.extend(_validate_commits(facts["commits"], path=f"{path}.commits"))
    errors.extend(_validate_decisions(facts["decisions"], path=f"{path}.decisions"))
    errors.extend(_validate_rounds(facts["rounds"], path=f"{path}.rounds"))
    errors.extend(_validate_commands(facts["commands"], path=f"{path}.commands"))
    errors.extend(_validate_done_cases(facts["done_cases"], path=f"{path}.done_cases"))
    errors.extend(_validate_limitation_items(facts["limitations"], path=f"{path}.limitations"))
    errors.extend(_validate_integration_obj(facts["integration"], path=f"{path}.integration"))
    errors.extend(_validate_stats_obj(facts["stats"], path=f"{path}.stats"))
    return errors


def validate_reporter_narrative(
    narrative: Any,
    *,
    candidate_ids: set[str] | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Validate the reporter agent's strict narrative response before assembly."""
    if not isinstance(narrative, dict):
        return ["narrative: must be a JSON object"]
    errors = _check_exact_keys(narrative, NARRATIVE_FIELDS, path="narrative")
    if errors:
        return errors

    if not _is_nonempty_str(narrative["summary"]):
        errors.append("narrative.summary: must be a non-empty string")
    if narrative["scope_note"] is not None and not _is_nonempty_str(narrative["scope_note"]):
        errors.append("narrative.scope_note: must be a non-empty string or null")
    errors.extend(
        _validate_concise_text(
            narrative["changes_narrative"],
            path="narrative.changes_narrative",
            max_chars=MAX_CHANGES_NARRATIVE_CHARS,
            nullable=False,
            check_headings=True,
        )
    )
    errors.extend(
        _validate_concise_text(
            narrative["screenshots_note"],
            path="narrative.screenshots_note",
            max_chars=MAX_SCREENSHOTS_NOTE_CHARS,
            nullable=True,
            check_headings=False,
            unit="single line",
        )
    )
    errors.extend(
        _validate_concise_text(
            narrative["decisions_and_rounds_narrative"],
            path="narrative.decisions_and_rounds_narrative",
            max_chars=MAX_DECISIONS_NARRATIVE_CHARS,
            nullable=True,
            check_headings=True,
        )
    )
    errors.extend(
        _validate_concise_text(
            narrative["limitations_summary"],
            path="narrative.limitations_summary",
            max_chars=MAX_LIMITATIONS_SUMMARY_CHARS,
            nullable=True,
            check_headings=True,
        )
    )

    shots = narrative["screenshots"]
    if not isinstance(shots, list):
        errors.append("narrative.screenshots: must be a list")
    else:
        seen_ids: set[str] = set()
        for idx, item in enumerate(shots):
            sp = f"narrative.screenshots[{idx}]"
            if not isinstance(item, dict):
                errors.append(f"{sp}: must be an object")
                continue
            errors.extend(_check_exact_keys(item, ("id", "caption"), path=sp))
            sid = item.get("id")
            if not isinstance(sid, str) or not _is_nonempty_str(sid):
                errors.append(f"{sp}.id: must be a non-empty string")
            else:
                if sid in seen_ids:
                    errors.append(f"{sp}.id: duplicate screenshot selection {sid!r}")
                seen_ids.add(sid)
                if candidate_ids is not None and sid not in candidate_ids:
                    errors.append(f"{sp}.id: unknown screenshot candidate {sid!r} (outside candidate set)")
            cap = item.get("caption")
            if not isinstance(cap, str):
                errors.append(f"{sp}.caption: must be a string")
            elif len(cap) > MAX_CAPTION_CHARS:
                errors.append(f"{sp}.caption: exceeds {MAX_CAPTION_CHARS} character limit (got {len(cap)})")

    caveats = narrative["caveats"]
    if not isinstance(caveats, list):
        errors.append("narrative.caveats: must be a list")
    else:
        for idx, cav in enumerate(caveats):
            cp = f"narrative.caveats[{idx}]"
            if not isinstance(cav, dict):
                errors.append(f"{cp}: must be an object")
                continue
            errors.extend(_check_exact_keys(cav, ("kind", "title", "detail"), path=cp))
            if cav.get("kind") not in REPORTER_CAVEAT_KINDS:
                errors.append(f"{cp}.kind: must be one of {REPORTER_CAVEAT_KINDS}, got {cav.get('kind')!r}")
            if not _is_nonempty_str(cav.get("title")):
                errors.append(f"{cp}.title: must be a non-empty string")
            if not _is_nonempty_str(cav.get("detail")):
                errors.append(f"{cp}.detail: must be a non-empty string")

    errors.extend(_check_no_local_paths_recursive(narrative, path="narrative", forbidden_roots=forbidden_roots))
    errors.extend(_check_no_secrets_recursive(narrative, path="narrative", secrets=secrets))
    return errors


def _validate_sections(
    sections: Any,
    *,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    if not isinstance(sections, list):
        return ["sections: must be a list of 9 section objects"]

    errors: list[str] = []
    if len(sections) != len(CANONICAL_SECTION_IDS):
        errors.append(
            f"sections: expected exactly {len(CANONICAL_SECTION_IDS)} sections, got {len(sections)}"
        )

    actual_ids = [s.get("id") if isinstance(s, dict) else None for s in sections]
    if tuple(actual_ids) != CANONICAL_SECTION_IDS:
        if len(sections) == len(CANONICAL_SECTION_IDS) and set(actual_ids) == set(CANONICAL_SECTION_IDS):
            errors.append(
                f"sections: wrong section order; expected {list(CANONICAL_SECTION_IDS)}, got {actual_ids}"
            )
        else:
            missing = [sid for sid in CANONICAL_SECTION_IDS if sid not in actual_ids]
            extra = [sid for sid in actual_ids if sid not in CANONICAL_SECTION_IDS]
            parts: list[str] = []
            if missing:
                parts.append(f"missing={missing}")
            if extra:
                parts.append(f"extra={extra}")
            if not parts:
                parts.append(f"order={actual_ids}")
            errors.append(f"sections: invalid section list ({', '.join(parts)})")
        return errors

    # 1. summary
    s0 = sections[0]
    errors.extend(_check_exact_keys(s0, ("id", "title", "text"), path="sections[0]"))
    if s0.get("title") != CANONICAL_SECTION_TITLES["summary"]:
        errors.append(f"sections[0].title: expected {CANONICAL_SECTION_TITLES['summary']!r}")
    if not _is_nonempty_str(s0.get("text")):
        errors.append("sections[0].text: must be a non-empty string")

    # 2. goal
    s1 = sections[1]
    errors.extend(_check_exact_keys(s1, ("id", "title", "original", "scope_note"), path="sections[1]"))
    if s1.get("title") != CANONICAL_SECTION_TITLES["goal"]:
        errors.append(f"sections[1].title: expected {CANONICAL_SECTION_TITLES['goal']!r}")
    if not _is_nonempty_str(s1.get("original")):
        errors.append("sections[1].original: must be a non-empty string")
    if s1.get("scope_note") is not None and not _is_nonempty_str(s1.get("scope_note")):
        errors.append("sections[1].scope_note: must be a non-empty string or null")

    # 3. changes
    s2 = sections[2]
    errors.extend(_check_exact_keys(s2, ("id", "title", "narrative", "phases", "commits"), path="sections[2]"))
    if s2.get("title") != CANONICAL_SECTION_TITLES["changes"]:
        errors.append(f"sections[2].title: expected {CANONICAL_SECTION_TITLES['changes']!r}")
    errors.extend(
        _validate_concise_text(
            s2.get("narrative"),
            path="sections[2].narrative",
            max_chars=MAX_CHANGES_NARRATIVE_CHARS,
            nullable=False,
            check_headings=True,
        )
    )
    errors.extend(_validate_phases(s2.get("phases"), path="sections[2].phases"))
    errors.extend(_validate_commits(s2.get("commits"), path="sections[2].commits"))

    # 4. screenshots
    s3 = sections[3]
    errors.extend(_check_exact_keys(s3, ("id", "title", "items", "note"), path="sections[3]"))
    if s3.get("title") != CANONICAL_SECTION_TITLES["screenshots"]:
        errors.append(f"sections[3].title: expected {CANONICAL_SECTION_TITLES['screenshots']!r}")
    errors.extend(
        _validate_concise_text(
            s3.get("note"),
            path="sections[3].note",
            max_chars=MAX_SCREENSHOTS_NOTE_CHARS,
            nullable=True,
            check_headings=False,
            unit="single line",
        )
    )
    items = s3.get("items")
    if not isinstance(items, list):
        errors.append("sections[3].items: must be a list")
    else:
        seen_ids: set[str] = set()
        for idx, item in enumerate(items):
            errors.extend(
                validate_screenshot_entry(
                    item,
                    path=f"sections[3].items[{idx}]",
                    forbidden_roots=forbidden_roots,
                )
            )
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                if item["id"] in seen_ids:
                    errors.append(f"sections[3].items[{idx}].id: duplicate screenshot id {item['id']!r}")
                seen_ids.add(item["id"])

    # 5. decisions_and_rounds
    s4 = sections[4]
    errors.extend(
        _check_exact_keys(s4, ("id", "title", "narrative", "decisions", "rounds"), path="sections[4]")
    )
    if s4.get("title") != CANONICAL_SECTION_TITLES["decisions_and_rounds"]:
        errors.append(f"sections[4].title: expected {CANONICAL_SECTION_TITLES['decisions_and_rounds']!r}")
    errors.extend(
        _validate_concise_text(
            s4.get("narrative"),
            path="sections[4].narrative",
            max_chars=MAX_DECISIONS_NARRATIVE_CHARS,
            nullable=True,
            check_headings=True,
        )
    )
    errors.extend(_validate_decisions(s4.get("decisions"), path="sections[4].decisions"))
    errors.extend(_validate_rounds(s4.get("rounds"), path="sections[4].rounds"))

    # 6. checks
    s5 = sections[5]
    errors.extend(_check_exact_keys(s5, ("id", "title", "commands", "done_cases"), path="sections[5]"))
    if s5.get("title") != CANONICAL_SECTION_TITLES["checks"]:
        errors.append(f"sections[5].title: expected {CANONICAL_SECTION_TITLES['checks']!r}")
    errors.extend(_validate_commands(s5.get("commands"), path="sections[5].commands"))
    errors.extend(_validate_done_cases(s5.get("done_cases"), path="sections[5].done_cases"))

    # 7. limitations
    s6 = sections[6]
    errors.extend(
        _check_exact_keys(s6, ("id", "title", "has_limitations", "summary", "items"), path="sections[6]")
    )
    if s6.get("title") != CANONICAL_SECTION_TITLES["limitations"]:
        errors.append(f"sections[6].title: expected {CANONICAL_SECTION_TITLES['limitations']!r}")
    if not isinstance(s6.get("has_limitations"), bool):
        errors.append("sections[6].has_limitations: must be a boolean")
    errors.extend(
        _validate_concise_text(
            s6.get("summary"),
            path="sections[6].summary",
            max_chars=MAX_LIMITATIONS_SUMMARY_CHARS,
            nullable=True,
            check_headings=True,
        )
    )
    lim_items = s6.get("items")
    errors.extend(_validate_limitation_items(lim_items, path="sections[6].items"))
    if isinstance(s6.get("has_limitations"), bool) and isinstance(lim_items, list):
        if s6["has_limitations"] and not lim_items:
            errors.append("sections[6].items: must be non-empty when has_limitations is true")
        if not s6["has_limitations"] and lim_items:
            errors.append("sections[6].items: must be empty when has_limitations is false")

    # Cross-check: every not_reached Done case must remain visible in limitations.
    if isinstance(s5.get("done_cases"), list) and isinstance(lim_items, list):
        lim_sources = {
            str(it.get("source"))
            for it in lim_items
            if isinstance(it, dict) and it.get("kind") == "unreached_case" and it.get("source") is not None
        }
        for dc in s5["done_cases"]:
            if isinstance(dc, dict) and dc.get("status") == "not_reached":
                dc_id = str(dc.get("id") or "")
                if dc_id and dc_id not in lim_sources:
                    errors.append(
                        f"sections[6].items: unreached Done case {dc_id!r} must be listed in limitations"
                    )

    # 8. integration
    s7 = sections[7]
    if s7.get("title") != CANONICAL_SECTION_TITLES["integration"]:
        errors.append(f"sections[7].title: expected {CANONICAL_SECTION_TITLES['integration']!r}")
    errors.extend(_validate_integration_obj(s7, path="sections[7]", include_section_meta=True))

    # 9. stats
    s8 = sections[8]
    if s8.get("title") != CANONICAL_SECTION_TITLES["stats"]:
        errors.append(f"sections[8].title: expected {CANONICAL_SECTION_TITLES['stats']!r}")
    errors.extend(_validate_stats_obj(s8, path="sections[8]", include_section_meta=True))

    return errors


def _validate_agreement_with_facts(
    doc: dict[str, Any],
    expected_facts: dict[str, Any],
) -> list[str]:
    """Verify deterministic facts in `doc` match Runweld's `expected_facts` exactly."""
    errors: list[str] = []
    if doc.get("title") != expected_facts.get("title"):
        errors.append("title: altered deterministic title does not match recorded facts")
    status = doc.get("status")
    if status == "ready":
        sections = doc.get("sections")
        if not isinstance(sections, list) or len(sections) != len(CANONICAL_SECTION_IDS):
            return errors
        by_id = {s["id"]: s for s in sections if isinstance(s, dict) and isinstance(s.get("id"), str)}
        if set(by_id) != set(CANONICAL_SECTION_IDS):
            return errors

        if by_id["goal"].get("original") != expected_facts.get("goal"):
            errors.append("sections[1].original: altered deterministic goal does not match recorded facts")
        if by_id["changes"].get("phases") != expected_facts.get("phases"):
            errors.append("sections[2].phases: altered deterministic phases do not match recorded facts")
        if by_id["changes"].get("commits") != expected_facts.get("commits"):
            errors.append("sections[2].commits: altered deterministic commits do not match recorded facts")
        if by_id["decisions_and_rounds"].get("decisions") != expected_facts.get("decisions"):
            errors.append("sections[4].decisions: altered deterministic decisions do not match recorded facts")
        if by_id["decisions_and_rounds"].get("rounds") != expected_facts.get("rounds"):
            errors.append("sections[4].rounds: altered deterministic rounds do not match recorded facts")
        if by_id["checks"].get("commands") != expected_facts.get("commands"):
            errors.append("sections[5].commands: altered deterministic check commands do not match recorded facts")
        if by_id["checks"].get("done_cases") != expected_facts.get("done_cases"):
            errors.append("sections[5].done_cases: altered deterministic Done cases do not match recorded facts")

        # Recorded limitations (unreached cases, deferred items) must all be preserved verbatim.
        actual_lims = by_id["limitations"].get("items")
        if isinstance(actual_lims, list):
            for req_lim in expected_facts.get("limitations") or []:
                if req_lim not in actual_lims:
                    errors.append(
                        f"sections[6].items: missing recorded limitation {req_lim.get('title')!r}"
                    )

        actual_integ = {k: v for k, v in by_id["integration"].items() if k not in ("id", "title")}
        if actual_integ != expected_facts.get("integration"):
            errors.append("sections[7]: altered deterministic integration facts do not match recorded facts")

        actual_stats = {k: v for k, v in by_id["stats"].items() if k not in ("id", "title")}
        if actual_stats != expected_facts.get("stats"):
            errors.append("sections[8]: altered deterministic stats do not match recorded facts")
    elif status in ("pending", "running", "failed"):
        actual_facts = doc.get("recorded_facts")
        if isinstance(actual_facts, dict) and actual_facts.get("phases") != expected_facts.get("phases"):
            errors.append("recorded_facts.phases: altered deterministic phases do not match recorded facts")
        elif actual_facts != expected_facts:
            errors.append("recorded_facts: does not match expected recorded facts")
    return errors


def _validate_agreement_with_candidates(
    doc: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> list[str]:
    """Verify every published screenshot matches a known candidate's deterministic bytes and metadata."""
    if doc.get("status") != "ready":
        return []
    sections = doc.get("sections")
    if not isinstance(sections, list) or len(sections) != len(CANONICAL_SECTION_IDS):
        return []
    shot_sec = sections[3]
    if not isinstance(shot_sec, dict) or not isinstance(shot_sec.get("items"), list):
        return []

    by_id = {str(c["id"]): c for c in candidates if isinstance(c, dict) and c.get("id")}
    errors: list[str] = []
    for idx, item in enumerate(shot_sec["items"]):
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if sid not in by_id:
            errors.append(f"sections[3].items[{idx}].id: screenshot {sid!r} is outside the candidate set")
            continue
        cand = by_id[sid]
        expected_kind = cand.get("kind") or "final"
        actual_kind = item["kind"] if "kind" in item else "final"
        if actual_kind != expected_kind:
            errors.append(
                f"sections[3].items[{idx}].kind: altered deterministic candidate field does not match captured evidence"
            )
        for field in (
            "name",
            "status",
            "source_case",
            "unavailable_reason",
            "mime_type",
            "size_bytes",
            "sha256",
            "data_base64",
        ):
            if item.get(field) != cand.get(field):
                errors.append(
                    f"sections[3].items[{idx}].{field}: altered deterministic candidate field does not match captured evidence"
                )
    return errors


def validate_final_report(
    doc: Any,
    *,
    expected_facts: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    expected_task_id: str | None = None,
    expected_project: str | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Validate a portable `final-report.json` document and return all violations."""
    if not isinstance(doc, dict):
        return ["document: must be a JSON object"]

    errors = _check_exact_keys(
        doc,
        (*TOP_LEVEL_FIELDS, "title"),
        required=TOP_LEVEL_FIELDS,
        path="document",
    )
    if errors:
        return errors

    if "title" in doc:
        errors.extend(_validate_optional_title(doc["title"], path="title"))

    if not _is_int(doc["schema_version"]) or doc["schema_version"] != FINAL_REPORT_SCHEMA_VERSION:
        errors.append(
            f"schema_version: expected integer {FINAL_REPORT_SCHEMA_VERSION}, got {doc['schema_version']!r}"
        )

    if not _is_nonempty_str(doc["task_id"]):
        errors.append("task_id: must be a non-empty string")
    elif expected_task_id is not None and doc["task_id"] != expected_task_id:
        errors.append(f"task_id: expected {expected_task_id!r}, got {doc['task_id']!r}")

    if not _is_nonempty_str(doc["project"]) or "/" not in doc["project"]:
        errors.append("project: must be a non-empty `<factory>/<slug>` string")
    elif expected_project is not None and doc["project"] != expected_project:
        errors.append(f"project: expected {expected_project!r}, got {doc['project']!r}")

    if not _is_int(doc["revision"]) or doc["revision"] < 1:
        errors.append(f"revision: must be an integer >= 1, got {doc['revision']!r}")

    status = doc["status"]
    if status not in FINAL_REPORT_STATUSES:
        errors.append(f"status: must be one of {FINAL_REPORT_STATUSES}, got {status!r}")
        return errors

    if status == "ready":
        if not _is_iso_utc(doc["generated_at"]):
            errors.append("generated_at: required ISO-8601 UTC timestamp when status is 'ready'")
        if doc["mode"] not in FINAL_REPORT_MODES:
            errors.append(f"mode: must be one of {FINAL_REPORT_MODES} when status is 'ready', got {doc['mode']!r}")
        if doc["error"] is not None:
            errors.append("error: must be null when status is 'ready'")
        if doc["recorded_facts"] is not None:
            errors.append("recorded_facts: must be null when status is 'ready'")
        errors.extend(_validate_sections(doc["sections"], forbidden_roots=forbidden_roots))
    else:
        if doc["generated_at"] is not None:
            errors.append(f"generated_at: must be null when status is {status!r}")
        if doc["mode"] is not None:
            errors.append(f"mode: must be null when status is {status!r}")
        if doc["sections"] is not None:
            errors.append(f"sections: must be null when status is {status!r}")
        if status == "failed":
            if not _is_nonempty_str(doc["error"]):
                errors.append("error: required non-empty cause when status is 'failed'")
        else:
            if doc["error"] is not None:
                errors.append(f"error: must be null when status is {status!r}")
        errors.extend(_validate_recorded_facts(doc["recorded_facts"], path="recorded_facts"))
        if isinstance(doc.get("recorded_facts"), dict) and doc.get("title") != doc["recorded_facts"].get("title"):
            errors.append("title: top-level title does not match recorded_facts.title")

    errors.extend(_check_no_local_paths_recursive(doc, path="", forbidden_roots=forbidden_roots))
    errors.extend(_check_no_secrets_recursive(doc, path="", secrets=secrets))

    if expected_facts is not None and not errors:
        errors.extend(_validate_agreement_with_facts(doc, expected_facts))
    elif expected_facts is not None:
        # Still report agreement mismatches if structural sections are intact.
        errors.extend(_validate_agreement_with_facts(doc, expected_facts))

    if candidates is not None:
        errors.extend(_validate_agreement_with_candidates(doc, candidates))

    # Deduplicate while preserving order.
    deduped: list[str] = []
    seen: set[str] = set()
    for err in errors:
        if err not in seen:
            seen.add(err)
            deduped.append(err)
    return deduped


def assemble_final_report(
    *,
    task_id: str,
    project: str,
    recorded_facts: dict[str, Any],
    candidates: list[dict[str, Any]] | None = None,
    narrative: dict[str, Any] | None = None,
    title: str | None = None,
    status: str = "ready",
    revision: int = 1,
    mode: str | None = None,
    generated_at: str | None = None,
    error: str | None = None,
    forbidden_roots: list[str] | tuple[str, ...] | None = None,
    secrets: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Assemble and strictly validate a status-aware portable final report."""
    if status not in FINAL_REPORT_STATUSES:
        raise RunweldError(
            "invalid-final-report",
            f"unsupported final report status {status!r}",
            f"use one of {', '.join(FINAL_REPORT_STATUSES)}",
        )

    facts_copy = copy.deepcopy(recorded_facts)
    has_title = title is not None or "title" in facts_copy
    resolved_title = title if title is not None else facts_copy.get("title")
    if title is not None and "title" not in facts_copy:
        facts_copy["title"] = title
    cand_list = copy.deepcopy(list(candidates or []))
    cand_by_id = {str(c["id"]): c for c in cand_list if isinstance(c, dict) and c.get("id")}

    if status != "ready":
        doc: dict[str, Any] = {
            "schema_version": FINAL_REPORT_SCHEMA_VERSION,
            "task_id": task_id,
            "project": project,
            "status": status,
            "revision": revision,
            "generated_at": None,
            "mode": None,
            "error": (
                redact_report_secrets(sanitize_text(error, forbidden_roots=forbidden_roots), *(secrets or ()))
                if isinstance(error, str)
                else error
            ),
            "recorded_facts": facts_copy,
            "sections": None,
        }
        if has_title:
            doc["title"] = resolved_title
        problems = validate_final_report(
            doc,
            expected_facts=facts_copy,
            expected_task_id=task_id,
            expected_project=project,
            forbidden_roots=forbidden_roots,
            secrets=secrets,
        )
        if problems:
            raise RunweldError("invalid-final-report", "; ".join(problems))
        return doc

    narr_errors = validate_reporter_narrative(
        narrative,
        candidate_ids=set(cand_by_id.keys()),
        forbidden_roots=forbidden_roots,
        secrets=secrets,
    )
    if narr_errors:
        raise RunweldError("invalid-final-report", "; ".join(narr_errors))
    assert isinstance(narrative, dict)

    selected_items: list[dict[str, Any]] = []
    for sel in narrative["screenshots"]:
        cand = cand_by_id[sel["id"]]
        selected_items.append(
            {
                "id": cand["id"],
                "name": cand["name"],
                "caption": sel["caption"],
                "kind": cand.get("kind") or "final",
                "status": cand["status"],
                "source_case": cand.get("source_case"),
                "unavailable_reason": cand.get("unavailable_reason"),
                "mime_type": cand.get("mime_type"),
                "size_bytes": cand.get("size_bytes"),
                "sha256": cand.get("sha256"),
                "data_base64": cand.get("data_base64"),
            }
        )

    limitation_items: list[dict[str, Any]] = list(facts_copy.get("limitations") or [])
    for cav in narrative["caveats"]:
        limitation_items.append(
            {
                "kind": cav["kind"],
                "title": cav["title"],
                "detail": cav["detail"],
                "source": "reporter",
            }
        )

    sections: list[dict[str, Any]] = [
        {
            "id": "summary",
            "title": CANONICAL_SECTION_TITLES["summary"],
            "text": narrative["summary"],
        },
        {
            "id": "goal",
            "title": CANONICAL_SECTION_TITLES["goal"],
            "original": facts_copy["goal"],
            "scope_note": narrative["scope_note"],
        },
        {
            "id": "changes",
            "title": CANONICAL_SECTION_TITLES["changes"],
            "narrative": narrative["changes_narrative"],
            "phases": facts_copy["phases"],
            "commits": facts_copy["commits"],
        },
        {
            "id": "screenshots",
            "title": CANONICAL_SECTION_TITLES["screenshots"],
            "items": selected_items,
            "note": narrative["screenshots_note"],
        },
        {
            "id": "decisions_and_rounds",
            "title": CANONICAL_SECTION_TITLES["decisions_and_rounds"],
            "narrative": narrative["decisions_and_rounds_narrative"],
            "decisions": facts_copy["decisions"],
            "rounds": facts_copy["rounds"],
        },
        {
            "id": "checks",
            "title": CANONICAL_SECTION_TITLES["checks"],
            "commands": facts_copy["commands"],
            "done_cases": facts_copy["done_cases"],
        },
        {
            "id": "limitations",
            "title": CANONICAL_SECTION_TITLES["limitations"],
            "has_limitations": bool(limitation_items),
            "summary": narrative["limitations_summary"],
            "items": limitation_items,
        },
        {
            "id": "integration",
            "title": CANONICAL_SECTION_TITLES["integration"],
            **facts_copy["integration"],
        },
        {
            "id": "stats",
            "title": CANONICAL_SECTION_TITLES["stats"],
            **facts_copy["stats"],
        },
    ]

    doc = {
        "schema_version": FINAL_REPORT_SCHEMA_VERSION,
        "task_id": task_id,
        "project": project,
        "status": "ready",
        "revision": revision,
        "generated_at": generated_at,
        "mode": mode,
        "error": None,
        "recorded_facts": None,
        "sections": sections,
    }
    if has_title:
        doc["title"] = resolved_title
    problems = validate_final_report(
        doc,
        expected_facts=facts_copy,
        candidates=cand_list,
        expected_task_id=task_id,
        expected_project=project,
        forbidden_roots=forbidden_roots,
        secrets=secrets,
    )
    if problems:
        raise RunweldError("invalid-final-report", "; ".join(problems))
    return doc


def final_report_schema() -> dict[str, Any]:
    """Return the machine-readable offline contract for `<task>/final-report.json`."""
    phases = {
        "type": "array",
        "deterministic": True,
        "description": (
            "Phases preserve recorded facts. Every phase includes waits when the complete plan graph is known. "
            "Legacy reports and reports from incomplete or invalid graphs omit waits on every phase. "
            "When waits is present, phase IDs are unique and dependencies are acyclic."
        ),
        "items": {
            "type": "object",
            "required": list(_PHASE_FIELDS),
            "additionalProperties": False,
            "properties": {
                "id": {"type": "integer", "minimum": 1, "description": "Phase number (n) from the plan."},
                "title": {"type": "string", "non_empty": True},
                "status": {"type": "string", "non_empty": True},
                "summary": {"type": "string", "nullable": True},
                "commits": {"type": "array", "items": {"type": "string", "format": "git-sha"}},
                "waits": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "uniqueItems": True,
                    "description": (
                        "Direct prerequisite phase IDs in recorded order, including forward references. "
                        "An empty list identifies a root. Every ID identifies another phase in the report."
                    ),
                },
            },
        },
    }
    title_field = {
        "type": "string",
        "required": False,
        "single_line": True,
        "max_chars": MAX_TASK_TITLE_CHARS,
        "description": (
            f"Optional short single-line task title (at most {MAX_TASK_TITLE_CHARS} characters). "
            "Emitted on newly generated reports; legacy reports without title remain valid."
        ),
    }
    commit_file = {
        "type": "object",
        "required": list(COMMIT_FILE_FIELDS),
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "non_empty": True},
            "old_path": {
                "type": "string",
                "nullable": True,
                "description": "Previous path when status is renamed or copied; null otherwise.",
            },
            "status": {"type": "string", "enum": list(COMMIT_FILE_STATUSES)},
            "additions": {"type": "integer", "minimum": 0},
            "deletions": {"type": "integer", "minimum": 0},
            "binary": {"type": "boolean"},
            "patch": {
                "type": "string",
                "nullable": True,
                "description": (
                    "Full sanitized unified diff string when binary is false (no byte truncation cap); "
                    "null when binary is true."
                ),
            },
        },
    }
    commits = {
        "type": "array",
        "deterministic": True,
        "order": "chronological_earliest_to_latest",
        "description": (
            "Commits in chronological earliest-to-latest order with phase_id and optional round_id attribution "
            "and optional full sanitized per-file diffs (legacy reports without round_id or files remain valid)."
        ),
        "items": {
            "type": "object",
            "required": list(_COMMIT_REQUIRED_FIELDS),
            "additionalProperties": False,
            "properties": {
                "sha": {"type": "string", "format": "git-sha"},
                "subject": {"type": "string", "non_empty": True},
                "phase_id": {"type": "integer", "minimum": 1, "nullable": True},
                "round_id": {"type": "integer", "minimum": 1, "nullable": True},
                "files": {
                    "type": "array",
                    "items": commit_file,
                    "description": (
                        "Full sanitized per-file diffs captured before worktree cleanup "
                        "(no byte truncation cap)."
                    ),
                },
            },
        },
    }
    narrative_limits = {
        "changes_narrative": {
            "nullable": False,
            "max_chars": MAX_CHANGES_NARRATIVE_CHARS,
            "single_paragraph": True,
            "forbids_newlines": True,
            "forbids_headings": True,
            "forbids_bullets": True,
        },
        "decisions_and_rounds_narrative": {
            "nullable": True,
            "max_chars": MAX_DECISIONS_NARRATIVE_CHARS,
            "single_paragraph": True,
            "forbids_newlines": True,
            "forbids_headings": True,
            "forbids_bullets": True,
        },
        "limitations_summary": {
            "nullable": True,
            "max_chars": MAX_LIMITATIONS_SUMMARY_CHARS,
            "single_paragraph": True,
            "forbids_newlines": True,
            "forbids_headings": True,
            "forbids_bullets": True,
        },
        "screenshots_note": {
            "nullable": True,
            "max_chars": MAX_SCREENSHOTS_NOTE_CHARS,
            "single_line": True,
            "forbids_newlines": True,
            "forbids_bullets": True,
        },
    }
    integration_fields = {
        "outcome": {"type": "string", "enum": list(INTEGRATION_OUTCOMES), "deterministic": True},
        "at": {"type": "string", "format": "iso-8601-utc", "nullable": True, "deterministic": True},
        "stage": {"type": "string", "deterministic": True},
        "mode": {"type": "string", "enum": list(FINISH_MODES), "nullable": True, "deterministic": True},
        "target": {"type": "string", "nullable": True, "deterministic": True},
        "branch": {"type": "string", "nullable": True, "deterministic": True},
        "merge_sha": {"type": "string", "nullable": True, "deterministic": True},
        "merge_sha_known": {"type": "boolean", "deterministic": True},
        "accepted_head": {
            "type": "string",
            "format": "git-sha",
            "nullable": True,
            "required": False,
            "deterministic": True,
            "description": (
                "Optional accepted commit SHA prior to integration (emitted on newly merged tasks; "
                "required when replayed is true; legacy reports omitting it remain valid)."
            ),
        },
        "replayed": {
            "type": "boolean",
            "required": False,
            "deterministic": True,
            "description": (
                "Optional indicator that accepted commits were replayed onto target during Finish "
                "(emitted on newly merged tasks; may only be true when outcome is merged and "
                "accepted_head is a valid commit SHA)."
            ),
        },
        "request_url": {"type": "string", "nullable": True, "deterministic": True},
        "cleanup_status": {"type": "string", "enum": list(CLEANUP_STATUSES), "deterministic": True},
        "cleanup_pending": {"type": "array", "deterministic": True},
        "by": {"type": "string", "nullable": True, "deterministic": True},
        "reason": {"type": "string", "nullable": True, "deterministic": True},
    }
    return {
        "schema_version": FINAL_REPORT_SCHEMA_VERSION,
        "filename": FINAL_REPORT_FILENAME,
        "statuses": list(FINAL_REPORT_STATUSES),
        "modes": list(FINAL_REPORT_MODES),
        "section_order": list(CANONICAL_SECTION_IDS),
        "top_level_fields": {
            "schema_version": {"type": "integer", "const": FINAL_REPORT_SCHEMA_VERSION, "required": True},
            "task_id": {"type": "string", "required": True},
            "project": {"type": "string", "pattern": "<factory>/<slug>", "required": True},
            "title": title_field,
            "status": {"type": "string", "enum": list(FINAL_REPORT_STATUSES), "required": True},
            "revision": {"type": "integer", "minimum": 1, "required": True},
            "generated_at": {"type": "string", "format": "iso-8601-utc", "nullable": True, "required": True},
            "mode": {"type": "string", "enum": list(FINAL_REPORT_MODES), "nullable": True, "required": True},
            "error": {"type": "string", "nullable": True, "required": True},
            "recorded_facts": {
                "type": "object",
                "nullable": True,
                "required": True,
                "properties": {
                    "title": title_field,
                    "phases": phases,
                    "commits": commits,
                    "integration": {
                        "type": "object",
                        "deterministic": True,
                        "properties": integration_fields,
                    },
                },
            },
            "sections": {"type": "array", "nullable": True, "required": True},
        },
        "status_requirements": {
            "pending": {
                "sections": "null",
                "recorded_facts": "required object",
                "generated_at": "null",
                "mode": "null",
                "error": "null",
            },
            "running": {
                "sections": "null",
                "recorded_facts": "required object",
                "generated_at": "null",
                "mode": "null",
                "error": "null",
            },
            "failed": {
                "sections": "null",
                "recorded_facts": "required object",
                "generated_at": "null",
                "mode": "null",
                "error": "required non-empty sanitized string",
            },
            "ready": {
                "sections": "required 9-element array in canonical section_order",
                "recorded_facts": "null",
                "generated_at": "required ISO-8601 UTC string",
                "mode": "required enum (agent | deterministic)",
                "error": "null",
            },
        },
        "sections": {
            "summary": {
                "order": 1,
                "title": CANONICAL_SECTION_TITLES["summary"],
                "description": "Outcome in two to four sentences.",
                "fields": {
                    "id": {"const": "summary"},
                    "title": {"const": CANONICAL_SECTION_TITLES["summary"]},
                    "text": {"type": "string", "non_empty": True},
                },
            },
            "goal": {
                "order": 2,
                "title": CANONICAL_SECTION_TITLES["goal"],
                "description": "Original goal (preserving language, local paths removed) and optional scope note.",
                "fields": {
                    "id": {"const": "goal"},
                    "title": {"const": CANONICAL_SECTION_TITLES["goal"]},
                    "original": {"type": "string", "non_empty": True, "deterministic": True},
                    "scope_note": {"type": "string", "nullable": True},
                },
            },
            "changes": {
                "order": 3,
                "title": CANONICAL_SECTION_TITLES["changes"],
                "description": (
                    "Concise single-paragraph overview of observable user and system changes "
                    "alongside recorded phases and chronological commits."
                ),
                "fields": {
                    "id": {"const": "changes"},
                    "title": {"const": CANONICAL_SECTION_TITLES["changes"]},
                    "narrative": {
                        "type": "string",
                        "non_empty": True,
                        **narrative_limits["changes_narrative"],
                    },
                    "phases": phases,
                    "commits": commits,
                },
            },
            "screenshots": {
                "order": 4,
                "title": CANONICAL_SECTION_TITLES["screenshots"],
                "description": "Selected final images and explicit unavailable entries.",
                "fields": {
                    "id": {"const": "screenshots"},
                    "title": {"const": CANONICAL_SECTION_TITLES["screenshots"]},
                    "items": {"type": "array"},
                    "note": {
                        "type": "string",
                        **narrative_limits["screenshots_note"],
                    },
                },
            },
            "decisions_and_rounds": {
                "order": 5,
                "title": CANONICAL_SECTION_TITLES["decisions_and_rounds"],
                "description": "Key decisions and follow-up rounds.",
                "fields": {
                    "id": {"const": "decisions_and_rounds"},
                    "title": {"const": CANONICAL_SECTION_TITLES["decisions_and_rounds"]},
                    "narrative": {
                        "type": "string",
                        **narrative_limits["decisions_and_rounds_narrative"],
                    },
                    "decisions": {"type": "array", "deterministic": True},
                    "rounds": {"type": "array", "deterministic": True},
                },
            },
            "checks": {
                "order": 6,
                "title": CANONICAL_SECTION_TITLES["checks"],
                "description": "Configured commands (full union required) and planned verification Done cases.",
                "fields": {
                    "id": {"const": "checks"},
                    "title": {"const": CANONICAL_SECTION_TITLES["checks"]},
                    "commands": {"type": "array", "deterministic": True, "statuses": list(COMMAND_STATUSES)},
                    "done_cases": {"type": "array", "deterministic": True, "statuses": list(DONE_CASE_STATUSES)},
                },
            },
            "limitations": {
                "order": 7,
                "title": CANONICAL_SECTION_TITLES["limitations"],
                "description": "Unreached cases, deferred items and caveats, plus optional concise summary.",
                "fields": {
                    "id": {"const": "limitations"},
                    "title": {"const": CANONICAL_SECTION_TITLES["limitations"]},
                    "has_limitations": {"type": "boolean"},
                    "summary": {
                        "type": "string",
                        **narrative_limits["limitations_summary"],
                    },
                    "items": {"type": "array", "kinds": list(LIMITATION_KINDS)},
                },
            },
            "integration": {
                "order": 8,
                "title": CANONICAL_SECTION_TITLES["integration"],
                "description": "Confirmed merge or early closure.",
                "fields": {
                    "id": {"const": "integration"},
                    "title": {"const": CANONICAL_SECTION_TITLES["integration"]},
                    **integration_fields,
                },
            },
            "stats": {
                "order": 9,
                "title": CANONICAL_SECTION_TITLES["stats"],
                "description": "Wall-clock elapsed time, summed agent time, token usage, work counts and models.",
                "fields": {
                    "id": {"const": "stats"},
                    "title": {"const": CANONICAL_SECTION_TITLES["stats"]},
                    "elapsed_seconds": {"type": "number", "nullable": True, "deterministic": True},
                    "agent_seconds": {"type": "number", "deterministic": True},
                    "tokens": {"type": "object", "keys": ["input", "cached", "output", "total"], "deterministic": True},
                    "counts": {"type": "object", "keys": ["phases", "cycles", "rounds", "attempts"], "deterministic": True},
                    "models": {"type": "array", "deterministic": True},
                },
            },
        },
        "image_limits": {
            "allowed_mime_types": list(ALLOWED_IMAGE_MIME_TYPES),
            "max_decoded_bytes": MAX_IMAGE_BYTES,
            "max_caption_chars": MAX_CAPTION_CHARS,
            "required_fields": list(SCREENSHOT_FIELDS),
            "optional_fields": list(SCREENSHOT_OPTIONAL_FIELDS),
            "kinds": list(SCREENSHOT_KINDS),
            "statuses": list(SCREENSHOT_STATUSES),
        },
        "narrative_response": {
            "required_fields": list(NARRATIVE_FIELDS),
            "screenshot_selection_fields": ["id", "caption"],
            "caveat_fields": ["kind", "title", "detail"],
            "caveat_kinds": list(REPORTER_CAVEAT_KINDS),
            "limits": narrative_limits,
        },
        "portability": {
            "forbids_local_paths": True,
            "forbids_local_secrets": True,
            "default_language": "en",
            "preserves_quoted_language": True,
            "self_contained_offline": True,
        },
    }
