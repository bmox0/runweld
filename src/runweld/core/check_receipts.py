"""Pure check equivalence fingerprinting, reuse eligibility, and compact brief receipts (Layer 0)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from runweld.core.io import sha256_json, sha256_text

CHECK_REUSE_BRIEF_INSTRUCTION = (
    "Do not re-run these commands on unchanged code, environment, or fixtures; "
    "only re-run when changing inputs/fixtures or independently reproducing a defect (state why)."
)

# Non-secret runtime/toolchain environment variables whose values affect check execution.
# Values are hashed into `env_digest` and NEVER stored raw in receipts.
RELEVANT_ENV_TOOL_PATH_KEYS: tuple[str, ...] = (
    "PATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "NVM_BIN",
    "NVM_DIR",
    "PYENV_VERSION",
    "PYENV_ROOT",
    "FNM_DIR",
    "VOLTA_HOME",
    "ASDF_DIR",
    "MISE_SHELL",
    "NODE_ENV",
    "NODE_OPTIONS",
    "PYTHONPATH",
    "PYTHONHOME",
    "RUSTUP_TOOLCHAIN",
    "CARGO_HOME",
    "GOROOT",
    "GOPATH",
    "JAVA_HOME",
    "RBENV_VERSION",
    "GEM_HOME",
    "SWIFT_TOOLCHAIN",
    "RUNWELD_PORT",
    "RUNWELD_DATA_DIR",
)

_RELEVANT_TOOL_KEY_SET = frozenset(RELEVANT_ENV_TOOL_PATH_KEYS)

# Volatile process/session variables excluded from env key fingerprinting to avoid false misses.
_VOLATILE_ENV_PREFIXES: tuple[str, ...] = (
    "RUNWELD_SUPERVISOR_",
    "LC_",
    "TERM",
    "ITERM_",
    "SSH_",
    "__CF",
    "XPC_",
    "Apple_",
    "VSCODE_",
    "COLORTERM",
    "SECURITYSESSIONID",
    "LaunchInstanceID",
)

_VOLATILE_ENV_KEYS = frozenset({
    "_",
    "SHLVL",
    "PWD",
    "OLDPWD",
    "TMPDIR",
    "USER",
    "LOGNAME",
    "SHELL",
    "HOME",
    "LANG",
    "COMMAND_MODE",
    "DISPLAY",
    "RUNWELD_PROJECT_KEY",
    "RUNWELD_TASK_ID",
    "RUNWELD_TASK_PATH",
    "RUNWELD_WORKTREE",
    "RUNWELD_STATE_DIR",
})

_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:SECRET|TOKEN|PASSWORD|PASSWD|PASS|PWD|API[_-]?KEY|PRIVATE[_-]?KEY|"
    r"ACCESS[_-]?KEY|AUTH|CREDENTIAL|COOKIE|SESSION[_-]?ID|BEARER|JWT|DSN|"
    r"DATABASE[_-]?URL|CONNECTION[_-]?STRING|CERT|SIGNING)(?:$|_)",
    re.IGNORECASE,
)


def is_secret_env_key(key: str) -> bool:
    """Return True when an environment variable name looks like a credential or secret."""
    return bool(_SECRET_KEY_RE.search(str(key or "").strip()))


def _is_volatile_env_key(key: str) -> bool:
    if key in _VOLATILE_ENV_KEYS:
        return True
    return any(key.startswith(prefix) for prefix in _VOLATILE_ENV_PREFIXES)


def compute_env_digest(
    *,
    tool_versions: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    env_keys: Iterable[str] | None = None,
    extra_tool_paths: Mapping[str, str] | None = None,
) -> str:
    """Compute a deterministic, secret-free runtime/environment digest.

    Includes:
    - probed runtime/tool versions (e.g. node, python3, git, cargo, go)
    - sorted relevant env key names (NEVER values)
    - SHA-256 hashes of non-secret tool path values (e.g. PATH, VIRTUAL_ENV, NVM_BIN)
    NEVER hashes or stores secret environment values.
    """
    norm_tools: dict[str, str] = {}
    if tool_versions:
        for key, val in tool_versions.items():
            k = str(key).strip()
            v = str(val).strip()
            if k and v:
                norm_tools[k] = v

    key_names: set[str] = set()
    if env_keys:
        for raw_key in env_keys:
            k = str(raw_key).strip()
            if k and not _is_volatile_env_key(k):
                key_names.add(k)

    tool_path_hashes: dict[str, str] = {}
    if env:
        for raw_key, raw_val in env.items():
            k = str(raw_key).strip()
            if not k or _is_volatile_env_key(k):
                continue
            if k in _RELEVANT_TOOL_KEY_SET:
                key_names.add(k)
                if not is_secret_env_key(k) and isinstance(raw_val, str) and raw_val.strip():
                    tool_path_hashes[k] = sha256_text(raw_val.strip())[:16]

    if extra_tool_paths:
        for raw_key, raw_val in extra_tool_paths.items():
            k = str(raw_key).strip()
            if not k or is_secret_env_key(k):
                continue
            if isinstance(raw_val, str) and raw_val.strip():
                tool_path_hashes[f"bin:{k}"] = sha256_text(raw_val.strip())[:16]

    payload = {
        "v": 1,
        "tool_versions": dict(sorted(norm_tools.items())),
        "env_keys": sorted(key_names),
        "tool_path_hashes": dict(sorted(tool_path_hashes.items())),
    }
    return sha256_json(payload)[:24]


def _normalize_tracked_fingerprint(tracked_fingerprint: Sequence[str] | str | None) -> Any:
    if tracked_fingerprint is None:
        return ""
    if isinstance(tracked_fingerprint, str):
        return tracked_fingerprint
    return [str(part) for part in tracked_fingerprint]


def _normalize_params(params: str | Mapping[str, Any] | None) -> Any:
    if params is None:
        return None
    if isinstance(params, str):
        cleaned = params.strip()
        return cleaned if cleaned else None
    return dict(sorted((str(k), v) for k, v in params.items()))


def compute_check_equivalence_key(
    *,
    cmd: str,
    head: str,
    clean: bool,
    tracked_fingerprint: Sequence[str] | str | None,
    env_digest: str,
    params: str | Mapping[str, Any] | None = None,
    fixture: str | None = None,
) -> str:
    """Compute a deterministic equivalence fingerprint for a check execution."""
    norm_fixture = fixture.strip() if isinstance(fixture, str) and fixture.strip() else None
    payload = {
        "v": 1,
        "cmd": str(cmd),
        "head": str(head).strip(),
        "clean": bool(clean),
        "tracked_fingerprint": _normalize_tracked_fingerprint(tracked_fingerprint),
        "env_digest": str(env_digest).strip(),
        "params": _normalize_params(params),
        "fixture": norm_fixture,
    }
    return sha256_json(payload)[:32]


def check_receipt_eligible_for_reuse(
    record: Mapping[str, Any],
    *,
    cmd: str,
    head: str,
    clean: bool,
    equivalence_key: str,
    base_sha: str | None = None,
    force: bool = False,
    rerun_reason: str | None = None,
) -> tuple[bool, str]:
    """Deterministically evaluate whether a stored check record satisfies reuse for a request.

    Enforced invariants:
    - Explicit `--force` or `--reason` ALWAYS forces fresh execution.
    - Dirty current worktree NEVER matches a clean receipt.
    - Baseline preflight results NEVER satisfy Review checks.
    - Interrupted, failed, non-zero, cleared, invalidated, or dirty-tree runs are NEVER reusable.
    - Exact command, HEAD, and equivalence key must match.
    """
    if force or (isinstance(rerun_reason, str) and rerun_reason.strip()):
        return False, "forced_rerun"
    if not clean:
        return False, "current_tree_dirty"
    if not isinstance(equivalence_key, str) or not equivalence_key.strip():
        return False, "missing_equivalence_key"
    if (
        record.get("baseline") is True
        or record.get("source") == "baseline"
        or record.get("stage") == "plan"
    ):
        return False, "baseline_not_reusable"
    norm_head = str(head).strip()
    if base_sha and record.get("head") == base_sha and norm_head != base_sha:
        return False, "baseline_head_mismatch"
    if record.get("cleared_at"):
        return False, "cleared"
    if record.get("invalidated") is True:
        return False, "invalidated"
    status = record.get("status")
    if status is not None and status not in ("done", "passed"):
        return False, "not_completed"
    if type(record.get("exit_code")) is not int or record.get("exit_code") != 0:
        return False, "non_zero_exit"
    if record.get("clean") is not True:
        return False, "dirty_tree"
    if record.get("cmd") != cmd:
        return False, "cmd_mismatch"
    if record.get("head") != norm_head:
        return False, "head_mismatch"
    if record.get("equivalence_key") != equivalence_key:
        return False, "equivalence_mismatch"
    return True, "matched"


def find_reusable_check_receipt(
    records: Sequence[Mapping[str, Any]],
    *,
    cmd: str,
    head: str,
    clean: bool,
    equivalence_key: str,
    base_sha: str | None = None,
    force: bool = False,
    rerun_reason: str | None = None,
) -> dict[str, Any] | None:
    """Return the matching passing executed check receipt eligible for reuse, or None."""
    if force or (isinstance(rerun_reason, str) and rerun_reason.strip()) or not clean:
        return None
    fallback: dict[str, Any] | None = None
    for rec in reversed(records):
        if not isinstance(rec, Mapping):
            continue
        ok, _ = check_receipt_eligible_for_reuse(
            rec,
            cmd=cmd,
            head=head,
            clean=clean,
            equivalence_key=equivalence_key,
            base_sha=base_sha,
            force=force,
            rerun_reason=rerun_reason,
        )
        if not ok:
            continue
        if not rec.get("reused"):
            return dict(rec)
        if fallback is None:
            fallback = dict(rec)
    return fallback


def _format_hhmm(raw_at: Any) -> str:
    if not isinstance(raw_at, str) or not raw_at.strip():
        return ""
    text = raw_at.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%H:%M")


def _compact_log_label(raw_log: Any, *, task_dir: Path | str | None = None) -> str:
    if not isinstance(raw_log, str) or not raw_log.strip():
        return ""
    log_str = raw_log.strip()
    log_path = Path(log_str)
    if task_dir is not None:
        try:
            rel = log_path.resolve().relative_to(Path(task_dir).resolve())
            return rel.as_posix()
        except (OSError, ValueError):
            pass
    parts = log_path.parts
    if "logs" in parts:
        idx = len(parts) - 1 - parts[::-1].index("logs")
        return Path(*parts[idx:]).as_posix()
    return log_path.name


def format_passed_check_receipt_line(
    record: Mapping[str, Any],
    *,
    task_dir: Path | str | None = None,
) -> str:
    """Format a single ultra-compact 1-line summary for a verified passing check."""
    cmd = str(record.get("cmd") or "").strip()
    head_short = str(record.get("head") or "").strip()[:8]
    hhmm = _format_hhmm(record.get("executed_at") or record.get("at"))
    log_label = _compact_log_label(record.get("log"), task_dir=task_dir)

    meta_parts: list[str] = []
    if hhmm:
        meta_parts.append(hhmm)
    if log_label:
        meta_parts.append(f"log: `{log_label}`")
    meta_suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
    return f"- `{cmd}` — PASSED at `{head_short}`{meta_suffix}"


def format_brief_check_receipts(
    records: Sequence[Mapping[str, Any]],
    *,
    head: str,
    task_dir: Path | str | None = None,
) -> list[str]:
    """Return ultra-compact passing check receipt lines for Reviewer/Verifier/Judge briefs.

    Emits zero log dumps, zero env dumps, and zero verbose JSON — strictly one concise
    instruction sentence plus a single 1-line receipt per unique passing clean check on `head`.
    """
    norm_head = str(head or "").strip()
    if not norm_head:
        return []
    latest_by_cmd: dict[str, Mapping[str, Any]] = {}
    order: list[str] = []
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        if rec.get("head") != norm_head or rec.get("cleared_at") or rec.get("invalidated") is True:
            continue
        if rec.get("baseline") is True or rec.get("source") == "baseline" or rec.get("stage") == "plan":
            continue
        cmd = str(rec.get("cmd") or "").strip()
        if not cmd:
            continue
        if cmd not in latest_by_cmd:
            order.append(cmd)
        latest_by_cmd[cmd] = rec

    passing_lines: list[str] = []
    for cmd in order:
        rec = latest_by_cmd[cmd]
        if type(rec.get("exit_code")) is not int or rec.get("exit_code") != 0:
            continue
        if rec.get("clean") is False:
            continue
        passing_lines.append(format_passed_check_receipt_line(rec, task_dir=task_dir))

    if not passing_lines:
        return []
    return [
        "",
        "## Verified passing checks",
        "",
        CHECK_REUSE_BRIEF_INSTRUCTION,
        *passing_lines,
    ]
