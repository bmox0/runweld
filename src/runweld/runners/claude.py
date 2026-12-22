"""Anthropic Claude Code CLI (`claude -p --output-format stream-json --verbose`) runner adapter."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
from typing import Any

from runweld.runners.base import (
    BaseRunner,
    EventCallback,
    RunEvent,
    RunRequest,
    RunResult,
    RunUsage,
    RunnerCapabilities,
    STREAM_LIMIT,
    ToolProbe,
    clean_subprocess_env,
    notify_spawn,
    read_stream_line,
    resolve_binary,
    terminate_process_group,
)

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?")

READ_ONLY_ALLOWED_TOOLS: tuple[str, ...] = (
    "Read",
    "Glob",
    "Grep",
    "LS",
    "Bash(git status)",
    "Bash(git status *)",
    "Bash(git diff)",
    "Bash(git diff *)",
    "Bash(git log)",
    "Bash(git log *)",
    "Bash(git show *)",
    "Bash(git blame *)",
    "Bash(git rev-parse *)",
    "Bash(ls)",
    "Bash(ls *)",
    "Bash(rg *)",
    "Bash(grep *)",
    "Bash(wc *)",
    "Bash(runweld next *)",
    "Bash(runweld task status *)",
    "Bash(runweld spec list *)",
    "Bash(runweld spec show *)",
)

READ_ONLY_DISALLOWED_TOOLS: tuple[str, ...] = ("Edit", "Write", "NotebookEdit")

_CLAUDE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_HAIKU_EFFORTS: tuple[str, ...] = ("low", "medium", "high")

KNOWN_CLAUDE_MODELS: tuple[dict[str, Any], ...] = (
    {
        "id": "claude-opus-4-6",
        "name": "Claude Opus 4.6",
        "efforts": list(_CLAUDE_EFFORTS),
        "default_effort": "high",
    },
    {
        "id": "claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "efforts": list(_CLAUDE_EFFORTS),
        "default_effort": "high",
    },
    {
        "id": "claude-haiku-4-5",
        "name": "Claude Haiku 4.5",
        "efforts": list(_HAIKU_EFFORTS),
        "default_effort": "medium",
    },
    {
        "id": "opus",
        "name": "Claude Opus (latest alias)",
        "efforts": list(_CLAUDE_EFFORTS),
        "default_effort": "high",
    },
    {
        "id": "sonnet",
        "name": "Claude Sonnet (latest alias)",
        "efforts": list(_CLAUDE_EFFORTS),
        "default_effort": "high",
    },
    {
        "id": "haiku",
        "name": "Claude Haiku (latest alias)",
        "efforts": list(_HAIKU_EFFORTS),
        "default_effort": "medium",
    },
)


def _claude_config_dir() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(raw).expanduser() if raw else (Path.home() / ".claude")


def _read_claude_default_model(config_dir: Path) -> str:
    env_model = (os.environ.get("ANTHROPIC_MODEL") or "").strip()
    if env_model:
        return env_model
    cfg = config_dir / "settings.json"
    if not cfg.is_file():
        return ""
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            val = data.get("model")
            return str(val).strip() if isinstance(val, str) else ""
    except (OSError, json.JSONDecodeError):
        return ""
    return ""


def claude_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess env with Runweld/herdr vars and CLAUDECODE stripped for nested invocations."""
    env = clean_subprocess_env(extra)
    env.pop("CLAUDECODE", None)
    return env


def claude_args(req: RunRequest, *, effort: str | None = None) -> list[str]:
    """Build non-interactive Claude Code CLI arguments for a RunRequest."""
    args: list[str] = ["-p", "--output-format", "stream-json", "--verbose"]

    if req.no_tools:
        args.extend(["--tools", "", "--permission-mode", "dontAsk", "--strict-mcp-config"])
    elif req.read_only:
        args.extend(
            [
                "--permission-mode",
                "dontAsk",
                "--allowedTools",
                ",".join(READ_ONLY_ALLOWED_TOOLS),
                "--disallowedTools",
                ",".join(READ_ONLY_DISALLOWED_TOOLS),
            ]
        )
    elif req.full_access:
        args.append("--dangerously-skip-permissions")
    else:
        args.extend(["--permission-mode", "acceptEdits"])

    if req.model and req.model.strip():
        args.extend(["--model", req.model.strip()])
    if effort:
        args.extend(["--effort", effort])

    resuming = bool(req.resume_session and not req.no_tools)
    if resuming and req.resume_session:
        args.extend(["--resume", req.resume_session])
    elif not req.persist_session or req.no_tools:
        args.append("--no-session-persistence")

    if req.system_prompt and not resuming:
        args.extend(["--append-system-prompt", req.system_prompt])

    if req.add_dirs and not req.no_tools:
        for d in req.add_dirs:
            ds = str(d).strip()
            if ds:
                args.extend(["--add-dir", ds])

    return args


def _describe_claude_tool(name: str, inp: dict[str, Any]) -> str:
    tname = (name or "tool").strip() or "tool"
    cmd = inp.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return f"{tname}: {cmd.strip().splitlines()[0][:320]}"
    for key in ("file_path", "path", "notebook_path", "pattern", "query", "url", "description", "prompt"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return f"{tname}: {val.strip().splitlines()[0][:320]}"
    return tname


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _as_list(val: Any) -> list[Any]:
    return val if isinstance(val, list) else []


def _safe_nonneg_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _extract_usage_tuple(usage_obj: Any) -> tuple[int, int, int] | None:
    if not isinstance(usage_obj, dict) or not usage_obj:
        return None
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    if not any(k in usage_obj for k in keys):
        return None
    raw_in = _safe_nonneg_int(usage_obj.get("input_tokens"))
    cache_create = _safe_nonneg_int(usage_obj.get("cache_creation_input_tokens"))
    cache_read = _safe_nonneg_int(usage_obj.get("cache_read_input_tokens"))
    out = _safe_nonneg_int(usage_obj.get("output_tokens"))
    return (raw_in + cache_create + cache_read, out, cache_read)


def _extract_model_usage_tuple(model_usage: Any) -> tuple[int, int, int] | None:
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    tot_in = 0
    tot_out = 0
    tot_cached = 0
    found = False
    for entry in model_usage.values():
        if not isinstance(entry, dict):
            continue
        raw_in = _safe_nonneg_int(entry.get("inputTokens") or entry.get("input_tokens"))
        cache_create = _safe_nonneg_int(
            entry.get("cacheCreationInputTokens") or entry.get("cache_creation_input_tokens")
        )
        cache_read = _safe_nonneg_int(entry.get("cacheReadInputTokens") or entry.get("cache_read_input_tokens"))
        out = _safe_nonneg_int(entry.get("outputTokens") or entry.get("output_tokens"))
        tot_in += raw_in + cache_create + cache_read
        tot_out += out
        tot_cached += cache_read
        found = True
    return (tot_in, tot_out, tot_cached) if found else None


def _extract_cost_usd(ev: dict[str, Any]) -> float | None:
    for key in ("total_cost_usd", "cost_usd"):
        raw = ev.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if val >= 0.0:
                return val
    return None


class ClaudeStreamParser:
    """Stateful parser for Claude Code `--output-format stream-json` NDJSON lines."""

    def __init__(self, *, session_id: str = "") -> None:
        self.session_id: str = session_id
        self.usage: RunUsage = RunUsage()
        self.cost_usd: float | None = None
        self.last_message: str = ""
        self.result_text: str = ""
        self.result_is_error: bool = False
        self.errors: list[str] = []
        self._emitted_session: str = session_id
        self._seen_message_usage: dict[str, tuple[int, int, int]] = {}
        self._anon_usage_seq: int = 0
        self._has_result_usage: bool = False
        self._last_text_msg_id: str = ""
        self._last_text_parts: list[str] = []
        self._streamed_text_chunks: list[str] = []
        self._saw_text_delta: bool = False
        self._saw_thinking_delta: bool = False
        self._emitted_any_text: bool = False

    @property
    def final_text(self) -> str:
        if self.result_text:
            return self.result_text
        if self.last_message:
            return self.last_message
        return "".join(self._streamed_text_chunks).strip()

    def _usage_event_data(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "input_tokens": self.usage.input_tokens,
            "output_tokens": self.usage.output_tokens,
            "cached_tokens": self.usage.cached_tokens,
        }
        if self.cost_usd is not None:
            data["cost_usd"] = self.cost_usd
        return data

    def _recompute_turn_usage(self) -> None:
        if self._has_result_usage:
            return
        in_tok = sum(t[0] for t in self._seen_message_usage.values())
        out_tok = sum(t[1] for t in self._seen_message_usage.values())
        cached_tok = sum(t[2] for t in self._seen_message_usage.values())
        self.usage.input_tokens = in_tok
        self.usage.output_tokens = out_tok
        self.usage.cached_tokens = cached_tok

    def feed_line(self, raw_line: str) -> list[RunEvent]:
        line = raw_line.strip()
        if not line:
            return []
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return [RunEvent(kind="status", text=line)]
        if not isinstance(ev, dict):
            return []

        events: list[RunEvent] = []
        sid = ev.get("session_id")
        if isinstance(sid, str) and sid and sid != self._emitted_session:
            self.session_id = sid
            self._emitted_session = sid
            events.append(RunEvent(kind="session", text=sid))

        etype = ev.get("type")
        if etype == "system":
            subtype = str(ev.get("subtype") or "")
            if subtype == "status":
                st_text = str(ev.get("status") or "").strip()
                if st_text:
                    events.append(RunEvent(kind="status", text=st_text))
            return events

        if etype == "stream_event":
            inner = _as_dict(ev.get("event"))
            itype = inner.get("type")
            if itype == "message_start":
                self._saw_text_delta = False
                self._saw_thinking_delta = False
                self._streamed_text_chunks.clear()
            elif itype == "content_block_delta":
                delta = _as_dict(inner.get("delta"))
                dtype = delta.get("type")
                if dtype == "text_delta":
                    txt = str(delta.get("text") or "")
                    if txt:
                        self._saw_text_delta = True
                        self._emitted_any_text = True
                        self._streamed_text_chunks.append(txt)
                        events.append(RunEvent(kind="text", text=txt, delta=True))
                elif dtype == "thinking_delta":
                    txt = str(delta.get("thinking") or delta.get("text") or "")
                    if txt:
                        self._saw_thinking_delta = True
                        events.append(RunEvent(kind="thinking", text=txt, delta=True))
            return events

        if etype == "assistant":
            msg = _as_dict(ev.get("message"))
            msg_id = str(msg.get("id") or "")
            blocks = _as_list(msg.get("content"))
            turn_texts: list[str] = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    txt = str(block.get("text") or "")
                    if txt:
                        turn_texts.append(txt)
                        if not self._saw_text_delta:
                            self._emitted_any_text = True
                            events.append(RunEvent(kind="text", text=txt))
                elif btype == "thinking":
                    txt = str(block.get("thinking") or block.get("text") or "").strip()
                    if txt and not self._saw_thinking_delta:
                        events.append(RunEvent(kind="thinking", text=txt[:500]))
                elif btype == "tool_use":
                    tid = str(block.get("id") or "")
                    tname = str(block.get("name") or "tool")
                    tinp = _as_dict(block.get("input"))
                    events.append(RunEvent(kind="tool", tool_id=tid, text=_describe_claude_tool(tname, tinp)))

            if turn_texts:
                joined = "\n".join(turn_texts).strip()
                if joined:
                    if msg_id and msg_id == self._last_text_msg_id:
                        self._last_text_parts.append(joined)
                    else:
                        self._last_text_msg_id = msg_id
                        self._last_text_parts = [joined]
                    self.last_message = "\n\n".join(self._last_text_parts).strip()

            self._saw_text_delta = False
            self._saw_thinking_delta = False

            u_tuple = _extract_usage_tuple(msg.get("usage"))
            if u_tuple is not None:
                key = msg_id or f"anon-{self._anon_usage_seq}"
                if not msg_id:
                    self._anon_usage_seq += 1
                self._seen_message_usage[key] = u_tuple
                self._recompute_turn_usage()
                events.append(RunEvent(kind="usage", data=self._usage_event_data()))

            err_code = ev.get("error")
            if isinstance(err_code, str) and err_code.strip():
                msg_err = err_code.strip()
                self.errors.append(msg_err)
                events.append(RunEvent(kind="error", text=msg_err))
            return events

        if etype == "user":
            msg = _as_dict(ev.get("message"))
            blocks = _as_list(msg.get("content"))
            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                tid = str(block.get("tool_use_id") or block.get("id") or "")
                ok_tool = not bool(block.get("is_error"))
                preview = _extract_tool_result_text(block.get("content"))[:400]
                events.append(RunEvent(kind="tool_result", tool_id=tid, ok=ok_tool, text=preview))
            return events

        if etype == "result":
            u_tuple = _extract_usage_tuple(ev.get("usage")) or _extract_model_usage_tuple(ev.get("modelUsage"))
            cost = _extract_cost_usd(ev)
            if cost is not None:
                self.cost_usd = cost
            if u_tuple is not None:
                self._has_result_usage = True
                self.usage.input_tokens = u_tuple[0]
                self.usage.output_tokens = u_tuple[1]
                self.usage.cached_tokens = u_tuple[2]
                events.append(RunEvent(kind="usage", data=self._usage_event_data()))
            elif cost is not None:
                events.append(RunEvent(kind="usage", data=self._usage_event_data()))

            subtype = str(ev.get("subtype") or "")
            is_err = bool(ev.get("is_error")) or subtype.startswith("error")
            raw_res = ev.get("result")
            res_str = raw_res.strip() if isinstance(raw_res, str) else ""
            if is_err:
                self.result_is_error = True
                err_list = _as_list(ev.get("errors"))
                parts = [str(e).strip() for e in err_list if str(e).strip()]
                if not parts:
                    err_obj = ev.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        parts.append(str(err_obj["message"]).strip())
                    elif isinstance(err_obj, str) and err_obj.strip():
                        parts.append(err_obj.strip())
                if not parts and res_str:
                    parts.append(res_str)
                err_msg = "; ".join(parts) if parts else (subtype or "claude result error")
                self.errors.append(err_msg)
                events.append(RunEvent(kind="error", text=err_msg))
            elif res_str:
                self.result_text = res_str
                if not self._emitted_any_text:
                    self._emitted_any_text = True
                    events.append(RunEvent(kind="text", text=res_str))
            return events

        if etype == "error":
            err_obj = _as_dict(ev.get("error"))
            msg_err = str(err_obj.get("message") or ev.get("message") or err_obj.get("type") or "claude error").strip()
            self.errors.append(msg_err)
            events.append(RunEvent(kind="error", text=msg_err))
            return events

        return events


class ClaudeRunner(BaseRunner):
    name = "claude"
    binary = "claude"
    capabilities = RunnerCapabilities(
        efforts=_CLAUDE_EFFORTS,
        supports_resume=True,
        supports_readonly=True,
    )

    async def probe(self, binary_override: str | None = None) -> ToolProbe:
        found = resolve_binary(self.binary, binary_override)
        if not found:
            return ToolProbe(
                name=self.name,
                binary=self.binary,
                available=False,
                error=f"`{binary_override or self.binary}` not found in PATH",
            )
        try:
            proc = await asyncio.create_subprocess_exec(
                found,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=claude_subprocess_env(),
                start_new_session=True,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=10.0)
            except asyncio.TimeoutError:
                await terminate_process_group(proc)
                return ToolProbe(
                    name=self.name,
                    binary=self.binary,
                    available=True,
                    path=found,
                    error="version check timed out",
                )
            text = f"{out_b.decode('utf-8', 'replace')}\n{err_b.decode('utf-8', 'replace')}".strip()
            m = _VERSION_RE.search(text)
            ver = m.group(0) if m else (text.splitlines()[0][:60] if text else None)
            return ToolProbe(name=self.name, binary=self.binary, available=True, path=found, version=ver)
        except OSError as exc:
            return ToolProbe(name=self.name, binary=self.binary, available=False, path=found, error=str(exc))

    async def list_models(self, binary_override: str | None = None) -> dict[str, Any]:
        exe = resolve_binary(self.binary, binary_override)
        if not exe:
            return {
                "ok": False,
                "provider": self.name,
                "models": [],
                "default_model": "",
                "source": "none",
                "error": f"`{binary_override or self.binary}` not found in PATH",
            }
        models: list[dict[str, Any]] = [
            {
                "id": m["id"],
                "name": m["name"],
                "efforts": list(m["efforts"]),
                "default_effort": m["default_effort"],
            }
            for m in KNOWN_CLAUDE_MODELS
        ]
        seen = {m["id"] for m in models}
        configured = _read_claude_default_model(_claude_config_dir())
        source = "builtin"
        if configured:
            source = "settings.json"
            if configured not in seen:
                models.insert(
                    0,
                    {
                        "id": configured,
                        "name": configured,
                        "efforts": list(_CLAUDE_EFFORTS),
                        "default_effort": "high",
                    },
                )
            default_model = configured
        else:
            default_model = "claude-sonnet-4-6"
        return {
            "ok": True,
            "provider": self.name,
            "models": models,
            "default_model": default_model,
            "source": source,
        }

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult:
        exe = resolve_binary(self.binary, req.binary_override)
        if not exe:
            return RunResult(ok=False, error=f"`{req.binary_override or self.binary}` not found in PATH")

        effort = self.effort_for(req.effort)
        argv = [exe, *claude_args(req, effort=effort)]
        env = claude_subprocess_env(req.env)
        parser = ClaudeStreamParser(session_id=req.resume_session or "")
        stderr_lines: list[str] = []
        stopped = False
        timed_out = False

        def emit(ev: RunEvent) -> None:
            if on_event:
                on_event(ev)

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(req.cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                start_new_session=True,
            )
        except OSError as exc:
            return RunResult(ok=False, error=f"failed to start claude: {exc}")

        notify_spawn(req, proc)
        stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
        assert stdin is not None and stdout is not None and stderr is not None
        try:
            stdin.write(req.prompt.encode("utf-8"))
            await stdin.drain()
            stdin.close()
        except OSError:
            pass

        async def read_stderr() -> None:
            while True:
                line = await read_stream_line(stderr)
                if not line:
                    break
                stderr_lines.append(line.decode("utf-8", "replace").rstrip())

        async def read_stdout() -> None:
            while True:
                raw = await read_stream_line(stdout)
                if not raw:
                    break
                for ev in parser.feed_line(raw.decode("utf-8", "replace")):
                    emit(ev)

        async def cancel_watcher() -> None:
            nonlocal stopped
            if req.cancel_event is None:
                return
            await req.cancel_event.wait()
            stopped = True
            await terminate_process_group(proc)

        stdout_task = asyncio.create_task(read_stdout())
        stderr_task = asyncio.create_task(read_stderr())
        cancel_task = asyncio.create_task(cancel_watcher())
        try:
            await asyncio.wait_for(proc.wait(), timeout=req.timeout_seconds)
        except asyncio.TimeoutError:
            timed_out = True
            await terminate_process_group(proc)
        finally:
            cancel_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

        text = parser.final_text
        if stopped:
            return RunResult(
                ok=False,
                text=text,
                usage=parser.usage,
                session_id=parser.session_id,
                stopped=True,
                error="Stopped",
            )
        if timed_out:
            return RunResult(
                ok=False,
                text=text,
                usage=parser.usage,
                session_id=parser.session_id,
                timed_out=True,
                error=f"claude timed out after {int(req.timeout_seconds)}s",
            )
        if proc.returncode != 0 or parser.result_is_error or (parser.errors and not text):
            err_msg = "\n".join([*parser.errors, *stderr_lines[-20:]]).strip() or f"claude exited {proc.returncode}"
            return RunResult(
                ok=False,
                text=text,
                usage=parser.usage,
                session_id=parser.session_id,
                error=err_msg,
                exit_code=proc.returncode,
            )
        return RunResult(
            ok=True,
            text=text,
            usage=parser.usage,
            session_id=parser.session_id,
            exit_code=proc.returncode,
        )
