"""Stdlib-only OSC 0, OSC 7501 (colon-base64), and PTY live stream renderer for Runweld terminals."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, TextIO

_VALID_OSC7501_STATES = frozenset({"idle", "working", "done", "blocked", "error", "clear"})
_VALID_OSC7501_KINDS = frozenset({"permission", "question", "auth"})

# Strip ANSI 7-bit/8-bit CSI, OSC, and single-char ESC sequences before removing raw control bytes.
_ANSI_ESC_RE = re.compile(
    r"(?:\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])|\x9b[0-?]*[ -/]*[@-~])"
)
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]+")
_IDENT_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f-\x9f:;=]+")
_WHITESPACE_RE = re.compile(r"\s+")

_PROVIDER_APPS: dict[str, str] = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "codex": "codex",
    "openai": "codex",
    "opencode": "opencode",
    "claude": "claude",
    "shell": "runweld",
}

_REPAIR_SUFFIX_RE = re.compile(r"-repair-(\d+)$")
_PHASE_RE = re.compile(r"^phase-(\d+)$")
_ROUND_RE = re.compile(r"^round-(\d+)$")
_FIX_RE = re.compile(r"^fix-c(\d+)-(\d+)$")
_REVIEW_RE = re.compile(r"^review-(?:cycle-|c)(\d+)(?:-.*)?$")
_VERIFY_RE = re.compile(r"^verify-(?:cycle-|c)(\d+)(?:-.*)?$")
_JUDGE_RE = re.compile(r"^judge-(?:cycle-|c)(\d+)(?:-v(\d+))?(?:-.*)?$")
_LAND_RE = re.compile(r"^land-(?:cycle-|c)(\d+)(?:-.*)?$")
_SCOUT_RE = re.compile(r"^scout-(?:\d+-)?(.+)$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_MAX_TITLE_CHARS = 80
_MAX_MSG_CHARS = 140
_TOOL_PREVIEW_CHARS = 300
_TOOL_PREVIEW_LINES = 4
_THINKING_PREVIEW_CHARS = 300
_THINKING_PREVIEW_LINES = 3


def sanitize_ident(value: str, *, max_len: int = 64) -> str:
    """Sanitize an unencoded OSC 7501 identifier field (strip controls, colons, semicolons, whitespace)."""
    stripped = _ANSI_ESC_RE.sub("", str(value or ""))
    clean = _IDENT_FORBIDDEN_RE.sub("", stripped)
    return clean[:max_len]


def _collapse_line(text: str) -> str:
    stripped = _ANSI_ESC_RE.sub("", str(text or ""))
    no_ctrl = _CTRL_ALL_RE.sub(" ", stripped)
    return _WHITESPACE_RE.sub(" ", no_ctrl).strip()


def _truncate_line(clean: str, max_len: int) -> str:
    if len(clean) <= max_len:
        return clean
    if max_len >= 4:
        return clean[: max_len - 1].rstrip() + "…"
    return clean[:max_len]


def sanitize_line(text: str, *, max_len: int = _MAX_MSG_CHARS) -> str:
    """Collapse text into a safe, single-line string free of control/escape bytes."""
    return _truncate_line(_collapse_line(text), max_len)


def _resolve_home(home: str | None) -> str:
    if home is not None:
        return str(home)
    env_home = os.environ.get("HOME")
    if env_home is not None:
        return env_home
    try:
        return str(Path.home())
    except (RuntimeError, OSError):
        return ""


def _path_variants(raw_path: str) -> list[str]:
    if not raw_path or not isinstance(raw_path, str) or not raw_path.startswith("/"):
        return []
    norm = os.path.normpath(raw_path)
    if len(norm) <= 1 or not norm.strip("/"):
        return []
    variants: list[str] = [norm]
    try:
        real = os.path.realpath(norm)
    except OSError:
        real = norm
    if len(real) > 1 and real.strip("/") and real not in variants:
        variants.append(real)
    for candidate in list(variants):
        if candidate in ("/private/tmp", "/private/var") or candidate.startswith(("/private/tmp/", "/private/var/")):
            short = candidate[len("/private") :]
            if len(short) > 1 and short not in variants:
                try:
                    if os.path.realpath(short) == real:
                        variants.append(short)
                except OSError:
                    pass
    return variants


def _compile_path_rules(
    cwd: str = "",
    home: str | None = None,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    raw_entries: list[tuple[str, bool, str]] = []
    for prefix in _path_variants(cwd):
        raw_entries.append((prefix, True, "."))
    for prefix in _path_variants(_resolve_home(home)):
        raw_entries.append((prefix, False, "~"))
    raw_entries.sort(key=lambda item: (len(item[0]), item[1]), reverse=True)
    seen: set[str] = set()
    compiled: list[tuple[re.Pattern[str], str]] = []
    for prefix, _is_cwd, replacement in raw_entries:
        if prefix in seen:
            continue
        seen.add(prefix)
        pattern = re.compile(
            rf"(?<![A-Za-z0-9._~/-]){re.escape(prefix)}(?=/|$|[^A-Za-z0-9._~/-])"
        )
        compiled.append((pattern, replacement))
    return tuple(compiled)


def _apply_path_rules(text: str, rules: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    if not text or not rules:
        return text
    out = text
    for pattern, replacement in rules:
        out = pattern.sub(replacement, out)
    return out


def shorten_paths(text: str, *, cwd: str = "", home: str | None = None) -> str:
    """Shorten absolute worktree (`cwd` -> `.`) and home (`home` -> `~`) paths in text."""
    raw = str(text or "")
    if not raw:
        return ""
    return _apply_path_rules(raw, _compile_path_rules(cwd=cwd, home=home))


def _sanitize_multiline(text: str) -> str:
    stripped = _ANSI_ESC_RE.sub("", str(text or ""))
    normalized = stripped.replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_KEEP_NEWLINE_RE.sub("", normalized)


def _b64_utf8(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def encode_osc0_title(title: str) -> str:
    """Encode a sanitized standard OSC 0 terminal/tab title sequence."""
    clean = sanitize_line(title, max_len=_MAX_TITLE_CHARS)
    return f"\x1b]0;{clean}\x07"


def encode_osc7501(
    state: str,
    *,
    app: str = "",
    title: str = "",
    msg: str = "",
    kind: str = "",
    progress: int | None = None,
    record_id: str = "",
) -> str:
    """Encode a verified herdr-core OSC 7501 status sequence (colon-separated, base64 title/msg)."""
    clean_state = sanitize_ident(state, max_len=24).lower()
    if clean_state not in _VALID_OSC7501_STATES:
        raise ValueError(f"invalid OSC 7501 state: {state!r}")

    parts: list[str] = []
    clean_id = sanitize_ident(record_id, max_len=64)
    if clean_id:
        parts.append(f"id={clean_id}")

    parts.append(f"state={clean_state}")

    if clean_state == "blocked" and kind:
        clean_kind = sanitize_ident(kind, max_len=24).lower()
        if clean_kind in _VALID_OSC7501_KINDS:
            parts.append(f"kind={clean_kind}")

    clean_app = sanitize_ident(app, max_len=32).lower()
    if clean_app:
        parts.append(f"app={clean_app}")

    if progress is not None and not isinstance(progress, bool):
        clamped = max(0, min(100, int(progress)))
        parts.append(f"progress={clamped}")

    clean_title = sanitize_line(title, max_len=_MAX_TITLE_CHARS)
    if clean_title:
        parts.append(f"title={_b64_utf8(clean_title)}")

    clean_msg = sanitize_line(msg, max_len=_MAX_MSG_CHARS)
    if clean_msg:
        parts.append(f"msg={_b64_utf8(clean_msg)}")

    return f"\x1b]7501;{':'.join(parts)}\x1b\\"


def provider_app_name(provider: str) -> str:
    """Map a Runweld provider identifier to its canonical Herdr OSC 7501 `app` name."""
    raw = sanitize_ident(str(provider or "").strip().lower(), max_len=32)
    if not raw:
        return "runweld"
    return _PROVIDER_APPS.get(raw, raw)


def _format_step_part(role: str, subkey: str) -> str:
    role_clean = sanitize_line(str(role or "").strip().lower(), max_len=32)
    sk_raw = sanitize_line(str(subkey or "").strip(), max_len=64)
    sk_lower = sk_raw.lower()

    repair_suffix = ""
    m_rep = _REPAIR_SUFFIX_RE.search(sk_lower)
    if m_rep:
        repair_suffix = f" (repair {int(m_rep.group(1))})"
        sk_raw = sk_raw[: m_rep.start()]
        sk_lower = sk_lower[: m_rep.start()]

    step = ""
    if m := _PHASE_RE.match(sk_lower):
        step = f"Phase {int(m.group(1))}"
    elif m := _ROUND_RE.match(sk_lower):
        step = f"Round {int(m.group(1))}"
    elif m := _FIX_RE.match(sk_lower):
        step = f"Fix {int(m.group(1))}.{int(m.group(2))}"
    elif m := _REVIEW_RE.match(sk_lower):
        step = f"Reviewer · C{int(m.group(1))}"
    elif m := _VERIFY_RE.match(sk_lower):
        step = f"Verifier · C{int(m.group(1))}"
    elif m := _JUDGE_RE.match(sk_lower):
        step = f"Judge · C{int(m.group(1))}"
    elif m := _LAND_RE.match(sk_lower):
        step = f"Lander · C{int(m.group(1))}"
    elif m := _SCOUT_RE.match(sk_raw):
        label = sanitize_line(m.group(1).replace("-", " "), max_len=32)
        step = f"Scout · {label}" if label else "Scout"
    elif sk_lower in ("draft-plan", "draft-spec", "plan-draft", "planner") or sk_lower.startswith("prep-") or (
        role_clean == "planner"
    ):
        step = "Planner"
    elif sk_lower == "prototyper" or role_clean == "prototyper":
        step = "Prototyper"
    elif sk_lower == "reporter" or sk_lower.startswith("final-report") or role_clean == "reporter":
        step = "Reporter"
    elif role_clean:
        step = role_clean.capitalize()
    elif sk_raw:
        step = sk_raw
    else:
        step = "Worker"

    return f"{step}{repair_suffix}"


def _slugify(text: str) -> str:
    return _SLUG_NON_ALNUM_RE.sub("-", text.lower()).strip("-")


def format_worker_slug(role: str, subkey: str) -> str:
    """Format a concise `[a-z0-9-]+` slug identifying a worker's step or role."""
    role_clean = _collapse_line(str(role or "")).lower()
    sk_lower = _collapse_line(str(subkey or "")).lower()

    repair_suffix = ""
    m_rep = _REPAIR_SUFFIX_RE.search(sk_lower)
    if m_rep:
        repair_suffix = f"-r{int(m_rep.group(1))}"
        sk_lower = sk_lower[: m_rep.start()]

    if m := _PHASE_RE.match(sk_lower):
        base = f"phase-{int(m.group(1))}"
    elif m := _ROUND_RE.match(sk_lower):
        base = f"round-{int(m.group(1))}"
    elif m := _FIX_RE.match(sk_lower):
        base = f"fix-c{int(m.group(1))}-{int(m.group(2))}"
    elif m := _REVIEW_RE.match(sk_lower):
        base = f"review-c{int(m.group(1))}"
    elif m := _VERIFY_RE.match(sk_lower):
        base = f"verify-c{int(m.group(1))}"
    elif m := _JUDGE_RE.match(sk_lower):
        ver = f"-v{int(m.group(2))}" if m.group(2) is not None else ""
        base = f"judge-c{int(m.group(1))}{ver}"
    elif m := _LAND_RE.match(sk_lower):
        base = f"land-c{int(m.group(1))}"
    elif m := _SCOUT_RE.match(sk_lower):
        label = _slugify(m.group(1))
        base = f"scout-{label}" if label else "scout"
    elif (
        sk_lower in ("draft-plan", "draft-spec", "plan-draft", "planner")
        or sk_lower.startswith("prep-")
        or role_clean == "planner"
    ):
        base = "planner"
    elif sk_lower == "prototyper" or sk_lower.startswith("prototyper-") or role_clean == "prototyper":
        base = "prototyper"
    elif sk_lower == "reporter" or sk_lower.startswith("final-report") or role_clean == "reporter":
        base = "reporter"
    else:
        base = _slugify(sk_lower) or _slugify(role_clean) or "worker"

    return f"{base}{repair_suffix}"


def format_worker_title(role: str, subkey: str, model: str, effort: str = "") -> str:
    """Format a concise worker tab/status title: `<model> [(<effort>)] · <Step>`."""
    model_clean = sanitize_line(str(model or ""), max_len=48)
    effort_clean = sanitize_line(str(effort or ""), max_len=16)
    role_clean = sanitize_line(str(role or ""), max_len=32)

    if model_clean:
        model_part = f"{model_clean} ({effort_clean})" if effort_clean else model_clean
    elif role_clean:
        model_part = role_clean.capitalize()
    else:
        model_part = "Worker"

    step_part = _format_step_part(role, subkey)
    return sanitize_line(f"{model_part} · {step_part}", max_len=_MAX_TITLE_CHARS)


def _compact_preview(text: str, *, max_chars: int = _TOOL_PREVIEW_CHARS, max_lines: int = _TOOL_PREVIEW_LINES) -> list[str]:
    clean = _sanitize_multiline(text).strip()
    if not clean:
        return []
    raw_lines = [line.rstrip() for line in clean.splitlines()]
    out: list[str] = []
    remaining = max_chars
    truncated = False
    for idx, line in enumerate(raw_lines):
        if idx >= max_lines:
            truncated = True
            break
        if remaining <= 0:
            truncated = True
            break
        if len(line) > remaining:
            piece = line[: max(0, remaining - 1)].rstrip() + "…" if remaining >= 4 else line[:remaining]
            out.append(piece)
            truncated = True
            break
        out.append(line)
        remaining -= len(line) + 1
    if truncated and out and not out[-1].endswith("…"):
        out[-1] = out[-1].rstrip() + "…"
    return out


def _safe_nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        return max(0, int(val))
    except (ValueError, TypeError):
        return 0


def _extract_usage_counts(usage: Any) -> tuple[int, int, int] | None:
    if usage is None:
        return None
    if isinstance(usage, dict):
        inp = _safe_nonneg_int(usage.get("input_tokens"))
        cached = _safe_nonneg_int(usage.get("cached_tokens"))
        out = _safe_nonneg_int(usage.get("output_tokens"))
        return (inp, cached, out) if (inp or cached or out) else None
    inp = _safe_nonneg_int(getattr(usage, "input_tokens", 0))
    cached = _safe_nonneg_int(getattr(usage, "cached_tokens", 0))
    out = _safe_nonneg_int(getattr(usage, "output_tokens", 0))
    return (inp, cached, out) if (inp or cached or out) else None


class WorkerStreamRenderer:
    """Render live redacted RunEvent streams, OSC 0 titles, and OSC 7501 status updates to a PTY."""

    def __init__(
        self,
        *,
        title: str,
        app: str,
        role: str,
        subkey: str,
        provider: str,
        model: str,
        effort: str = "",
        task_uid: str = "",
        cwd: str = "",
        home: str | None = None,
        stream: TextIO | None = None,
        osc_enabled: bool = True,
        record_id: str = "",
    ) -> None:
        self.title = sanitize_line(title, max_len=_MAX_TITLE_CHARS)
        self.app = provider_app_name(app) if app else provider_app_name(provider)
        self.role = sanitize_line(role, max_len=32)
        self.subkey = sanitize_line(subkey, max_len=64)
        self.provider = sanitize_line(provider, max_len=32)
        self.model = sanitize_line(model, max_len=48)
        self.effort = sanitize_line(effort, max_len=16)
        self.task_uid = sanitize_line(task_uid, max_len=80)
        self.cwd = sanitize_line(cwd, max_len=160)
        self._path_rules = _compile_path_rules(cwd, home)
        self._stream: TextIO = sys.stdout if stream is None else stream
        self._osc_enabled = bool(osc_enabled)
        self._record_id = sanitize_ident(record_id, max_len=64)
        self._in_delta_kind: str | None = None
        self._last_osc: tuple[str, str, str, int | None] | None = None
        self._started_monotonic = time.monotonic()
        self._last_usage: tuple[int, int, int] | None = None

    def _write(self, data: str) -> None:
        self._stream.write(data)
        self._stream.flush()

    def _close_delta(self) -> None:
        if self._in_delta_kind is None:
            return
        if self._in_delta_kind == "thinking" and self._osc_enabled:
            self._write("\x1b[0m\n")
        else:
            self._write("\n")
        self._in_delta_kind = None

    def _format_osc_msg(self, msg: str, *, max_len: int = _MAX_MSG_CHARS) -> str:
        collapsed = _collapse_line(msg)
        shortened = _apply_path_rules(collapsed, self._path_rules)
        return _truncate_line(shortened, max_len)

    def _emit_osc7501(
        self,
        state: str,
        msg: str = "",
        *,
        kind: str = "",
        progress: int | None = None,
        force: bool = False,
        max_len: int = _MAX_MSG_CHARS,
    ) -> None:
        if not self._osc_enabled:
            return
        clean_msg = self._format_osc_msg(msg, max_len=max_len)
        key = (state, clean_msg, kind, progress)
        if not force and key == self._last_osc:
            return
        self._last_osc = key
        seq = encode_osc7501(
            state,
            app=self.app,
            title=self.title,
            msg=clean_msg,
            kind=kind,
            progress=progress,
            record_id=self._record_id,
        )
        self._write(seq)

    def start(self, msg: str = "Starting worker") -> None:
        """Emit initial OSC 0 title, OSC 7501 working status, and compact worker header banner."""
        self._started_monotonic = time.monotonic()
        if self._osc_enabled:
            self._write(encode_osc0_title(self.title))
        self._emit_osc7501("working", msg, force=True)

        model_desc = f"{self.model} ({self.effort})" if (self.model and self.effort) else (self.model or "default")
        step_desc = f"{self.role}/{self.subkey}" if (self.role and self.subkey) else (self.subkey or self.role or "worker")
        lines = [
            f"Runweld worker started. {self.title}",
            f"  step: {step_desc} · provider: {self.provider or self.app} · model: {model_desc}",
        ]
        meta_parts: list[str] = []
        if self.task_uid:
            meta_parts.append(f"task: {self.task_uid}")
        if self.cwd:
            meta_parts.append(f"cwd: {self.cwd}")
        if meta_parts:
            lines.append("  " + " · ".join(meta_parts))
        self._write("\n".join(lines) + "\n")

    def provider_started(self) -> None:
        """Record that the provider subprocess started."""
        self._close_delta()
        self._write("Provider process started.\n")
        self._emit_osc7501("working", "Provider started")

    def handle_event(self, ev_dict: dict[str, Any]) -> None:
        """Render one already-redacted RunEvent dictionary to the PTY and update OSC 7501."""
        kind = str(ev_dict.get("kind") or "")
        text = str(ev_dict.get("text") or "")
        delta = bool(ev_dict.get("delta"))
        ok = ev_dict.get("ok")
        data = ev_dict.get("data") if isinstance(ev_dict.get("data"), dict) else {}

        if kind == "session":
            self._close_delta()
            sid = sanitize_line(text, max_len=120)
            if sid:
                self._write(f"session: {sid}\n")
            self._emit_osc7501("working", "Session ready")
            return

        if kind == "thinking":
            if delta:
                chunk = _sanitize_multiline(text)
                if not chunk:
                    return
                if self._in_delta_kind != "thinking":
                    if not chunk.strip():
                        return
                    self._close_delta()
                    prefix = "\x1b[2m[thinking] " if self._osc_enabled else "[thinking] "
                    self._write(prefix)
                    self._in_delta_kind = "thinking"
                if chunk.endswith("\n"):
                    if self._osc_enabled:
                        self._write(chunk[:-1] + "\x1b[0m\n")
                    else:
                        self._write(chunk)
                    self._in_delta_kind = None
                else:
                    self._write(chunk)
            else:
                self._close_delta()
                lines = _compact_preview(
                    text,
                    max_chars=_THINKING_PREVIEW_CHARS,
                    max_lines=_THINKING_PREVIEW_LINES,
                )
                if not lines:
                    return
                body = " ".join(lines)
                if self._osc_enabled:
                    self._write(f"\x1b[2m[thinking] {body}\x1b[0m\n")
                else:
                    self._write(f"[thinking] {body}\n")
            return

        if kind == "tool":
            self._close_delta()
            collapsed_tool = _collapse_line(text) or "tool"
            tool_line = _truncate_line(collapsed_tool, 160)
            self._write(f"▸ {tool_line}\n")
            self._emit_osc7501("working", collapsed_tool, max_len=120)
            return

        if kind == "tool_result":
            self._close_delta()
            mark = "✓" if ok is not False else "✕"
            preview = _compact_preview(text, max_chars=_TOOL_PREVIEW_CHARS, max_lines=_TOOL_PREVIEW_LINES)
            if not preview:
                self._write(f"  {mark}\n")
            elif len(preview) == 1:
                self._write(f"  {mark} {preview[0]}\n")
            else:
                block = "\n".join(f"    {line}" for line in preview)
                self._write(f"  {mark}\n{block}\n")
            return

        if kind == "text":
            chunk = _sanitize_multiline(text)
            if delta:
                if not chunk:
                    return
                if self._in_delta_kind != "text":
                    self._close_delta()
                    self._in_delta_kind = "text"
                self._write(chunk)
                if chunk.endswith("\n"):
                    self._in_delta_kind = None
            else:
                self._close_delta()
                if not chunk.strip():
                    return
                suffix = "" if chunk.endswith("\n") else "\n"
                self._write(chunk + suffix)
            return

        if kind == "usage":
            self._close_delta()
            counts = _extract_usage_counts(data)
            if counts is not None:
                self._last_usage = counts
                inp, cached, out = counts
                self._write(f"tokens: in={inp} cached={cached} out={out}\n")
            return

        if kind == "status":
            self._close_delta()
            collapsed_status = _collapse_line(text)
            if collapsed_status:
                clean_status = _truncate_line(collapsed_status, 160)
                self._write(f"{clean_status}\n")
                self._emit_osc7501("working", collapsed_status, max_len=120)
            return

        if kind == "error":
            self._close_delta()
            collapsed_err = _collapse_line(text) or "provider error"
            clean_err = _truncate_line(collapsed_err, 240)
            self._write(f"[error] {clean_err}\n")
            self._emit_osc7501("error", collapsed_err, max_len=120)
            return

    def finish(
        self,
        outcome: str,
        *,
        usage: Any = None,
        duration_s: float | None = None,
        detail: str = "",
    ) -> None:
        """Flush open delta output, print concise completion footer, and emit final OSC 7501."""
        self._close_delta()
        outcome_clean = sanitize_ident(outcome, max_len=24).lower() or "completed"
        elapsed = (time.monotonic() - self._started_monotonic) if duration_s is None else max(0.0, float(duration_s))
        counts = _extract_usage_counts(usage) or self._last_usage

        summary_bits = [f"{elapsed:.1f}s"]
        if counts is not None:
            inp, cached, out = counts
            summary_bits.append(f"tokens: in={inp} cached={cached} out={out}")
        meta = f" ({' · '.join(summary_bits)})" if summary_bits else ""
        collapsed_detail = _collapse_line(detail)
        detail_clean = _truncate_line(collapsed_detail, 140)
        suffix = f" — {detail_clean}" if detail_clean else ""
        self._write(f"Runweld worker {outcome_clean}. Result saved.{meta}{suffix}\n")

        state_map = {
            "completed": "done",
            "done": "done",
            "failed": "error",
            "error": "error",
            "stopped": "idle",
            "blocked": "blocked",
        }
        final_state = state_map.get(outcome_clean, "idle")
        final_msg = collapsed_detail or f"{outcome_clean} ({elapsed:.1f}s)"
        self._emit_osc7501(final_state, final_msg, force=True, max_len=_MAX_MSG_CHARS)
