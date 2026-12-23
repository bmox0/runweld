"""Pure Layer-0 shell check fault classifier shared by baseline and review."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from runweld.core.baseline import _command_step_id
from runweld.core.io import read_direct_bytes_bounded

CHECK_CLASSIFICATIONS = (
    "environment_error",
    "transient_error",
    "known_baseline_failure",
    "code_failure",
    "unknown",
)

REVIEW_CHECK_BLOCKER_REASONS = frozenset({
    "environment_error",
    "transient_error",
    "unknown_check_failure",
})

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_CLOCK_TS_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|m)\b", re.I)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_PID_RE = re.compile(r"\bpid[=:\s]+\d+\b", re.I)
_VOLATILE_PATH_RE = re.compile(r"(?:/private)?/(?:tmp|var/folders|Users/[^/\s]+|home/[^/\s]+)/[^\s:'\"]+/")
_BOILERPLATE_LINE_RE = re.compile(r"^(?:\$\s+.+|exit:\s*-?\d+)\s*$")
_GENERIC_EXIT_RE = re.compile(r"^exited\s+\d+:", re.I)

# Baseline config-error patterns (shared with baseline preflight)
_SHELL_CONFIG_ERROR_RE = re.compile(
    r"(?:^|\n)(?:/bin/sh|sh|bash|zsh|dash):\s*.*(?:"
    r"syntax error|not found|no such file|permission denied|unexpected|bad substitution"
    r")",
    re.I,
)
_CLI_FLAG_ERROR_RE = re.compile(
    r"(?:unrecognized arguments:|unknown option:|invalid option|no such option:)",
    re.I,
)

# Transient error patterns (network, timeout, HTTP 502/503/504, lock busy)
_TRANSIENT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:EAI_AGAIN|Temporary failure in name resolution)\b", re.I), "Transient DNS resolution failure"),
    (re.compile(r"\b(?:ETIMEDOUT|ConnectTimeoutError|ReadTimeoutError|TLS handshake timeout|i/o timeout|Check timed out)\b", re.I), "Transient timeout while running check"),
    (re.compile(r"\b(?:ECONNRESET|ECONNABORTED|ConnectionResetError|socket hang up)\b", re.I), "Transient network connection reset"),
    (re.compile(r"(?:HTTP[/\d.\s]*\s*50[234]\b|\b502\s+Bad Gateway\b|\b503\s+Service Unavailable\b|\b504\s+Gateway Timeout\b|status(?:\s+code)?\s*[:=]?\s*50[234]\b)", re.I), "Transient upstream HTTP 5xx response"),
    (re.compile(r"\b(?:SQLITE_BUSY|database is locked|Resource temporarily unavailable|EAGAIN|EBUSY|index\.lock|Another git process seems to be running|Blocking waiting for file lock|could not get lock|lock file is held)\b", re.I), "Transient lock contention"),
)

# Environment error patterns (ABI mismatch, missing runtime/binary/venv, local service down, disk full, permission denied)
_ENVIRONMENT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:NODE_MODULE_VERSION|ERR_DLOPEN_FAILED|compiled against a different Node\.js version"
            r"|incompatible compiled module|Could not locate the bindings file|Cannot find native binding"
            r"|invalid ELF header|wrong architecture|incompatible architecture|bad CPU type in executable"
            r"|symbol not found in flat namespace|undefined symbol:[^\n]*napi_"
            r"|cannot open shared object file|dyld[^\n]*Library not loaded)",
            re.I,
        ),
        "Native addon / ABI mismatch in local runtime environment",
    ),
    (
        re.compile(r"(?:\bENOSPC\b|no space left on device|\bdisk full\b|\bSQLITE_FULL\b|database or disk is full)", re.I),
        "Local disk space exhausted (ENOSPC)",
    ),
    (
        re.compile(
            r"(?:\bECONNREFUSED\b|connection refused"
            r"|Cannot connect to the Docker daemon|Is the docker daemon running"
            r"|could not connect to server|database system is not ready|psql: error: connection to server"
            r"|Can't connect to (?:local )?MySQL server|redis\.exceptions\.ConnectionError"
            r"|Unable to boot the Simulator|No booted simulator|No devices are booted|CoreSimulator[^\n]*unavailable"
            r"|xcrun: error:[^\n]*unable to find"
            r"|\bEADDRINUSE\b|address already in use)",
            re.I,
        ),
        "Required local service, database, daemon, or simulator is unavailable",
    ),
    (
        re.compile(
            r"(?:(?:^|\n)(?:/bin/)?(?:sh|bash|zsh|dash):[^\n]*(?:command not found|not found)"
            r"|(?:^|\n)[^\n]*env:[^\n]*No such file or directory"
            r"|bad interpreter:[^\n]*No such file or directory"
            r"|executable file not found in \$PATH"
            r"|(?:^|\n)[^\n]*python[\d.]*:\s+No module named\s+['\"]?(?:pytest|ruff|pyright|mypy|flake8|black|isort|pip|venv|unittest|tox|nox|coverage|poetry|uv)\b"
            r"|Cannot find module ['\"](?:vitest|jest|eslint|typescript|tsx|ts-node|playwright|@playwright/test|cypress|webpack|vite|rollup|esbuild|better-sqlite3|sharp|sqlite3|canvas|bcrypt|node-sass)['\"]"
            r"|(?:virtualenv|venv|\.venv|conda env|pyenv|nvm|rbenv|rustup)\b[^\n]*(?:not found|does not exist|missing|corrupt|broken)"
            r"|Please run ['\"]?(?:npm|pnpm|yarn|bun|pip|uv|poetry|bundle)\s+install"
            r"|Executable doesn't exist at [^\n]*ms-playwright|browserType\.launch: Executable doesn't exist)",
            re.I,
        ),
        "Missing binary, interpreter, virtualenv, or runtime tooling dependency",
    ),
    (
        re.compile(
            r"(?:(?:^|\n)(?:/bin/)?(?:sh|bash|zsh|dash):[^\n]*Permission denied"
            r"|cannot execute binary file"
            r"|\bEACCES\b:?\s*permission denied"
            r"|PermissionError:[^\n]*(?:Errno 13|Permission denied)[^\n]*(?:/usr/|/opt/|/var/|/tmp/|node_modules|\.venv|docker\.sock|bin/)"
            r"|Operation not permitted[^\n]*(?:socket|docker|/var/|/usr/))",
            re.I,
        ),
        "Permission denied on runtime tooling or executable",
    ),
)

# Ordinary code failure patterns (tests, assertions, lint, typecheck, compile, runtime exceptions)
_CODE_FAILURE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:Traceback \(most recent call last\):"
            r"|\b(?:AssertionError|SyntaxError|IndentationError|NameError|TypeError|AttributeError"
            r"|ValueError|KeyError|IndexError|ZeroDivisionError|ImportError|ModuleNotFoundError"
            r"|RuntimeError|UnboundLocalError|ReferenceError)\b)",
        ),
        "Code exception or test assertion failure",
    ),
    (
        re.compile(
            r"(?:(?:^|\n)\s*(?:FAILED|FAIL)\s+\S+"
            r"|===\s*FAILURES\s*===|===\s*ERRORS\s*==="
            r"|FAIL:\s+test_\w+"
            r"|--- FAIL:\s+\S+"
            r"|test result:\s*FAILED"
            r"|Test Files\s+\d+\s+failed|Tests\s+\d+\s+failed"
            r"|Expected:[^\n]*\n\s*Received:"
            r"|Assertion failed"
            r"|Ran \d+ tests?[^\n]*\n\s*FAILED"
            r"|(?:^|\n)not ok \d+\b"
            r"|panicked at\b)",
            re.M,
        ),
        "Test suite failure in healthy environment",
    ),
    (
        re.compile(
            r"(?:Found \d+ errors?\."
            r"|\b\d+ errors?, \d+ warnings?"
            r"|error TS\d+:"
            r"|error\[E\d+\]:"
            r"|could not compile\b"
            r"|:\d+:\d+:\s+(?:[A-Z]{1,4}\d{3,4}\b|error:)"
            r"|scripts/check:\s+\S+\s+failed"
            r"|\b(?:R1|R2|R3|ALLOWLIST|BUDGET|FRONT):\s+[1-9]\d*\s+findings?\b"
            r"|\d+ problems? \(\d+ errors?)",
        ),
        "Lint, typecheck, or compilation failure",
    ),
)

_SALIENT_LINE_RE = re.compile(
    r"(?:error|fail|failed|exception|assert|traceback|enoent|enospc|eacces|econnrefused|"
    r"etimedout|eai_again|econnreset|node_module_version|err_dlopen_failed|sqlite_busy|"
    r"not found|permission denied|timed out|50[234]\b)",
    re.I,
)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _clean_lines(text: str) -> list[str]:
    cleaned: list[str] = []
    for raw in _strip_ansi(text).splitlines():
        line = raw.strip()
        if not line or _BOILERPLATE_LINE_RE.match(line):
            continue
        cleaned.append(line)
    return cleaned


def normalize_error_signature(text: str) -> str:
    """Extract a stable normalized failure signature from check output for baseline comparison."""
    lines = _clean_lines(text)
    if not lines:
        return ""
    salient = [line for line in lines if _SALIENT_LINE_RE.search(line)]
    chosen = salient[:6] if salient else lines[-4:]
    normalized_parts: list[str] = []
    for line in chosen:
        s = _ISO_TS_RE.sub("<ts>", line)
        s = _CLOCK_TS_RE.sub("<time>", s)
        s = _DURATION_RE.sub("<dur>", s)
        s = _HEX_ADDR_RE.sub("<hex>", s)
        s = _PID_RE.sub("pid=<pid>", s)
        s = _VOLATILE_PATH_RE.sub("<path>/", s)
        s = re.sub(r"\s+", " ", s).strip().lower()
        if s and s not in normalized_parts:
            normalized_parts.append(s)
    return "\n".join(normalized_parts)[:500]


def extract_evidence_excerpt(output: str, *, max_lines: int = 8, max_chars: int = 600) -> str:
    """Return a concise redacted excerpt highlighting the primary error lines."""
    lines = _clean_lines(output)
    if not lines:
        return ""
    salient = [line for line in lines if _SALIENT_LINE_RE.search(line)]
    selected = salient[:max_lines] if salient else lines[-max_lines:]
    excerpt = "\n".join(selected)
    if len(excerpt) > max_chars:
        excerpt = excerpt[: max_chars - 1].rstrip() + "…"
    return excerpt


def baseline_is_clean(baseline: dict[str, Any] | None, cmd: str | None = None) -> bool:
    """Return True when persisted baseline preflight passed cleanly (globally or for `cmd`)."""
    if not isinstance(baseline, dict) or not baseline:
        return False
    status = str(baseline.get("status") or "")
    if status == "passed":
        return True
    if status == "passed_with_accepted_failures" and cmd:
        steps = baseline.get("steps")
        if isinstance(steps, dict):
            step_id = _command_step_id("check", cmd)
            step = steps.get(step_id)
            if isinstance(step, dict) and step.get("status") == "passed":
                return True
            for rec in steps.values():
                if (
                    isinstance(rec, dict)
                    and rec.get("kind") == "check"
                    and (rec.get("command") == cmd or rec.get("label") == cmd)
                    and rec.get("status") == "passed"
                ):
                    return True
    return False


def _read_persisted_log_bounded(log_path: str | None, *, max_bytes: int = 65536) -> str:
    if not isinstance(log_path, str) or not log_path.strip():
        return ""
    path = Path(log_path)
    try:
        raw = read_direct_bytes_bounded(path, max_bytes=max_bytes)
    except (OSError, ValueError):
        return ""
    return raw.decode("utf-8", errors="replace")


def match_accepted_baseline_failure(
    cmd: str,
    exit_code: int,
    output: str,
    baseline: dict[str, Any] | None,
    *,
    baseline_log_text: str | None = None,
) -> dict[str, Any] | None:
    """Match a failing review check against an already-accepted failure in persisted baseline state."""
    if not isinstance(baseline, dict):
        return None
    raw_steps = baseline.get("steps")
    raw_accepted = baseline.get("accepted_failures")
    if not isinstance(raw_steps, dict) or not isinstance(raw_accepted, dict) or not raw_accepted:
        return None

    expected_step_id = _command_step_id("check", cmd)
    candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for step_id, acc in raw_accepted.items():
        if not isinstance(acc, dict):
            continue
        step = raw_steps.get(step_id)
        if not isinstance(step, dict):
            continue
        if step.get("kind") != "check":
            continue
        cmd_matches = (
            step_id == expected_step_id
            or step.get("command") == cmd
            or step.get("label") == cmd
        )
        if not cmd_matches:
            continue
        if step.get("status") not in ("failed", "unavailable"):
            continue
        # Ensure acceptance still matches the recorded baseline step fingerprint/base.
        if (
            step.get("scope_fingerprint")
            and acc.get("scope_fingerprint")
            and step["scope_fingerprint"] != acc["scope_fingerprint"]
        ):
            continue
        if (
            step.get("base_sha")
            and acc.get("base_sha")
            and step["base_sha"] != acc["base_sha"]
        ):
            continue
        candidates.append((str(step_id), step, acc))

    if not candidates:
        return None

    review_sig = normalize_error_signature(output)
    review_norm_all = normalize_error_signature(output)
    for step_id, step, acc in candidates:
        bl_exit = step.get("exit_code")
        if isinstance(bl_exit, int) and bl_exit != exit_code:
            continue
        bl_sig = str(step.get("error_signature") or "").strip()
        if not bl_sig:
            bl_text = baseline_log_text if baseline_log_text is not None else _read_persisted_log_bounded(step.get("log_path"))
            bl_detail = str(step.get("detail") or "").strip()
            bl_sig = normalize_error_signature(bl_text or bl_detail)

        if review_sig and bl_sig:
            if review_sig == bl_sig:
                return {"step_id": step_id, "step": step, "accepted": acc}
            # Allow substantive single-line detail signature match when review output has extra context lines.
            bl_lines = [ln for ln in bl_sig.splitlines() if ln and not _GENERIC_EXIT_RE.match(ln)]
            rev_lines = [ln for ln in review_norm_all.splitlines() if ln]
            if bl_lines and all(any(bl_ln in rv_ln or rv_ln in bl_ln for rv_ln in rev_lines) for bl_ln in bl_lines):
                return {"step_id": step_id, "step": step, "accepted": acc}
        elif not review_sig and not bl_sig and isinstance(bl_exit, int) and bl_exit == exit_code:
            return {"step_id": step_id, "step": step, "accepted": acc}

    return None


def classify_baseline_shell_failure(
    exit_code: int,
    output: str,
    *,
    cmd: str = "",
    is_setup: bool = False,
) -> str:
    """Classify a non-zero baseline preflight shell exit into a baseline fault category."""
    del cmd
    if exit_code in (126, 127):
        return "config_error"
    text = _strip_ansi(output or "")
    if _SHELL_CONFIG_ERROR_RE.search(text) or _CLI_FLAG_ERROR_RE.search(text):
        return "config_error"
    if is_setup:
        return "environment_error"
    for pattern, _reason in _ENVIRONMENT_PATTERNS:
        if pattern.search(text):
            return "environment_error"
    return "base_failure"


def classify_check_failure(
    *,
    cmd: str,
    exit_code: int,
    output: str = "",
    log_path: str | None = None,
    baseline: dict[str, Any] | None = None,
    is_setup: bool = False,
) -> dict[str, Any]:
    """Classify a non-zero shell check outcome into structured fault metadata."""
    clean_output = _strip_ansi(output or "")
    excerpt = extract_evidence_excerpt(clean_output)
    evidence: dict[str, Any] = {
        "excerpt": excerpt,
        "log_path": log_path,
    }

    # 1. Exact command + normalized signature match against an already-accepted baseline failure
    matched_bl = match_accepted_baseline_failure(cmd, exit_code, clean_output, baseline)
    if matched_bl is not None:
        step_id = matched_bl["step_id"]
        acc_reason = str(matched_bl["accepted"].get("reason") or "accepted known baseline failure")
        return {
            "classification": "known_baseline_failure",
            "reason": f"Matches accepted baseline failure `{step_id}` ({acc_reason})",
            "evidence": evidence,
            "baseline_match": step_id,
            "uncertainty": None,
            "next_step": "Keep visible for Reviewer/Judge/owner; do not open a Fix for this accepted baseline failure.",
        }

    # 2. Transient network, timeout, HTTP 502/503/504, or lock-busy failures
    if exit_code == 124:
        return {
            "classification": "transient_error",
            "reason": f"Check `{cmd}` timed out (exit 124)",
            "evidence": evidence,
            "baseline_match": None,
            "uncertainty": None,
            "next_step": "Allow one bounded retry; if it fails again, inspect the log and resume with `runweld run <task> --clear-blocker`.",
        }
    for pattern, reason in _TRANSIENT_PATTERNS:
        if pattern.search(clean_output):
            return {
                "classification": "transient_error",
                "reason": reason,
                "evidence": evidence,
                "baseline_match": None,
                "uncertainty": None,
                "next_step": "Allow one bounded retry; if it fails again, verify network/locks and resume with `runweld run <task> --clear-blocker`.",
            }

    # 3. Environment failures (ABI mismatch, missing runtime/binary, local service down, ENOSPC, permission denied)
    if exit_code == 127:
        return {
            "classification": "environment_error",
            "reason": f"Command or binary not found (exit 127) while running `{cmd}`",
            "evidence": evidence,
            "baseline_match": None,
            "uncertainty": None,
            "next_step": "Install or restore the missing runtime/tool in PATH, then resume with `runweld run <task> --clear-blocker`.",
        }
    if exit_code == 126:
        return {
            "classification": "environment_error",
            "reason": f"Permission denied or non-executable tooling (exit 126) while running `{cmd}`",
            "evidence": evidence,
            "baseline_match": None,
            "uncertainty": None,
            "next_step": "Fix executable permissions on the runtime tooling, then resume with `runweld run <task> --clear-blocker`.",
        }
    for pattern, reason in _ENVIRONMENT_PATTERNS:
        if pattern.search(clean_output):
            return {
                "classification": "environment_error",
                "reason": reason,
                "evidence": evidence,
                "baseline_match": None,
                "uncertainty": None,
                "next_step": "Repair the local environment (runtime/ABI/service/disk/permissions), then rerun checks with `runweld run <task> --clear-blocker`.",
            }
    if is_setup:
        return {
            "classification": "environment_error",
            "reason": f"Workspace setup command failed (exit {exit_code})",
            "evidence": evidence,
            "baseline_match": None,
            "uncertainty": None,
            "next_step": "Fix the local environment or workspace setup prerequisites, then resume with `runweld run <task> --clear-blocker`.",
        }

    # 4. Ordinary code failure (test assertion, lint, typecheck, compile, behavioral exception)
    for pattern, reason in _CODE_FAILURE_PATTERNS:
        if pattern.search(clean_output):
            return {
                "classification": "code_failure",
                "reason": reason,
                "evidence": evidence,
                "baseline_match": None,
                "uncertainty": None,
                "next_step": "Route to Review Fix to resolve the code/test failure and rerun checks.",
            }

    # 5. Ambiguous / unknown failure — surface explicit uncertainty instead of guessing
    if baseline_is_clean(baseline, cmd):
        return {
            "classification": "unknown",
            "reason": f"Check `{cmd}` exited {exit_code} with an unrecognized failure signature",
            "evidence": evidence,
            "baseline_match": None,
            "uncertainty": (
                "Failure signature is ambiguous (no clear environment, transient, or test/lint/compile pattern matched), "
                "but persisted baseline preflight passed cleanly."
            ),
            "next_step": "Route to Fix with explicit uncertainty note; inspect the check log to confirm whether this is a code defect or environment issue.",
        }
    return {
        "classification": "unknown",
        "reason": f"Check `{cmd}` exited {exit_code} with an unrecognized failure signature and no passing baseline",
        "evidence": evidence,
        "baseline_match": None,
        "uncertainty": (
            "Baseline comparison is unavailable (baseline preflight is missing or did not pass cleanly) "
            "and the failure signature is ambiguous."
        ),
        "next_step": "Inspect the check log to distinguish an environment issue from a code regression, then repair or record the check and resume with `runweld run <task> --clear-blocker`.",
    }


def check_failure_routes_to_fix(
    classification: str | None,
    *,
    baseline: dict[str, Any] | None,
    cmd: str,
) -> bool:
    """Return True when a failing check should enter the Review Fix loop."""
    if classification == "code_failure":
        return True
    if classification == "unknown":
        return baseline_is_clean(baseline, cmd)
    if classification in ("environment_error", "transient_error", "known_baseline_failure"):
        return False
    # Fallback for unclassified legacy records without classification field
    return True


def check_failure_blocks_review(
    classification: str | None,
    *,
    baseline: dict[str, Any] | None,
    cmd: str,
) -> bool:
    """Return True when a failing check must pause/block Review instead of invoking Reviewer or Fix."""
    if classification in ("environment_error", "transient_error"):
        return True
    if classification == "unknown":
        return not baseline_is_clean(baseline, cmd)
    return False
