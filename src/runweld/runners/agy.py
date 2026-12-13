"""Antigravity CLI (`agy acp`) JSON-RPC 2.0 runner adapter."""

from __future__ import annotations

import asyncio
import json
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
    clean_subprocess_env,
    notify_spawn,
    read_stream_line,
    resolve_binary,
    terminate_process_group,
)

_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$")
_READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "list_dir",
        "find_by_name",
        "grep_search",
        "search_web",
        "read_url_content",
        "Read",
        "Glob",
        "Grep",
        "LS",
    }
)
_READ_ONLY_CMD_PREFIXES = (
    "git status",
    "git diff",
    "git log",
    "git show",
    "git blame",
    "git rev-parse",
    "ls",
    "cat ",
    "head ",
    "tail ",
    "wc ",
    "rg ",
    "grep ",
    "find ",
    "runweld next",
    "runweld task status",
    "runweld task list",
    "runweld spec list",
    "runweld spec show",
    "runweld task config",
    "runweld task executors",
    "runweld profile list",
)
_MUTATING_CMD_TOKENS = (" >", ">>", "| tee", "rm ", "mv ", "cp ", "chmod ", "git commit", "git push", "git reset", "git checkout")


def agy_model_id(model: str | None, effort: str | None, available: list[str]) -> str | None:
    if not model:
        return None
    m = model.strip()
    if not m:
        return None
    if not effort or _EFFORT_SUFFIX_RE.search(m):
        return m
    candidate = f"{m}-{effort}"
    return candidate if (not available or candidate in available) else m


def _is_readonly_allowed(tool_call: dict[str, Any]) -> tuple[bool, str]:
    name = str(tool_call.get("name") or "")
    kind = str(tool_call.get("kind") or "")
    args = tool_call.get("rawInput") or tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    if name in _READ_ONLY_TOOLS or kind in ("read", "search"):
        return True, ""
    if name in ("run_command", "Bash", "shell", "terminal") or kind == "execute":
        cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
        if any(tok in cmd for tok in _MUTATING_CMD_TOKENS):
            return False, f"mutating shell command blocked in read-only mode: {cmd[:120]}"
        if any(cmd == p.strip() or cmd.startswith(p) for p in _READ_ONLY_CMD_PREFIXES):
            return True, ""
        return False, f"command blocked in read-only mode: {cmd[:120]}"
    return False, f"tool `{name}` blocked in read-only mode"


def _permission_outcome(options: Any, allow: bool) -> dict[str, Any]:
    opts = options if isinstance(options, list) else []
    wanted_kinds = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
    for kind in wanted_kinds:
        for opt in opts:
            if isinstance(opt, dict) and opt.get("kind") == kind and opt.get("optionId"):
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


def _describe_tool(name: str, args: dict[str, Any]) -> str:
    cmd = args.get("CommandLine") or args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return f"{name}: {cmd.strip().splitlines()[0][:140]}"
    for key in ("Path", "path", "AbsolutePath", "file_path", "TargetFile", "Query", "query"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            return f"{name}: {v.strip()[:140]}"
    return name


class _AcpRpc:
    def __init__(self, stdin: asyncio.StreamWriter) -> None:
        self._stdin = stdin
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}

    async def request(self, method: str, params: dict[str, Any], *, timeout: float = 1800.0) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    def respond(self, req_id: Any, result: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "id": req_id, "result": result})

    def fail(self, req_id: Any, message: str, code: int = -32601) -> None:
        self._write({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def settle(self, msg: dict[str, Any]) -> bool:
        if "method" in msg or "id" not in msg:
            return False
        req_id = msg.get("id")
        fut = self._pending.pop(req_id, None)
        if fut is None or fut.done():
            return True
        if "error" in msg and msg["error"]:
            err = msg["error"]
            text = err.get("message") if isinstance(err, dict) else str(err)
            fut.set_exception(RuntimeError(str(text or "ACP error")))
        else:
            res = msg.get("result")
            fut.set_result(res if isinstance(res, dict) else {})
        return True

    def close(self, reason: str = "agy ACP closed") -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        self._pending.clear()
        try:
            if not self._stdin.is_closing():
                self._stdin.close()
        except Exception:
            pass

    def _write(self, payload: dict[str, Any]) -> None:
        if self._stdin.is_closing():
            return
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._stdin.write(line)


class AgyRunner(BaseRunner):
    name = "agy"
    binary = "agy"
    capabilities = RunnerCapabilities(
        efforts=("low", "medium", "high", "xhigh"),
        supports_resume=True,
        supports_readonly=True,
    )

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult:
        exe = resolve_binary(self.binary, req.binary_override)
        if not exe:
            return RunResult(ok=False, error=f"`{req.binary_override or self.binary}` not found in PATH")

        args = [exe, "acp", "--disable-telemetry"]
        for d in req.add_dirs:
            args.extend(["--add-dir", str(d)])

        env = clean_subprocess_env(req.env)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(req.cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                start_new_session=True,
            )
        except OSError as exc:
            return RunResult(ok=False, error=f"failed to start agy: {exc}")

        notify_spawn(req, proc)
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        rpc = _AcpRpc(proc.stdin)
        usage = RunUsage()
        answer_chunks: list[str] = []
        tool_since = False
        session_id = req.resume_session or ""
        denied_reasons: dict[str, str] = {}
        stderr_lines: list[str] = []
        stopped = False
        timed_out = False
        protocol_error = ""

        def emit(ev: RunEvent) -> None:
            if on_event:
                on_event(ev)

        async def read_stderr() -> None:
            while True:
                line = await read_stream_line(proc.stderr)
                if not line:
                    break
                stderr_lines.append(line.decode("utf-8", "replace").rstrip())

        async def read_stdout() -> None:
            nonlocal tool_since
            try:
                while True:
                    raw = await read_stream_line(proc.stdout)
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        emit(RunEvent(kind="status", text=line))
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if rpc.settle(msg):
                        continue
                    method = msg.get("method")
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    if method == "session/update":
                        upd = params.get("update") if isinstance(params.get("update"), dict) else {}
                        kind = upd.get("sessionUpdate")
                        if kind == "agent_message_chunk":
                            content = upd.get("content") if isinstance(upd.get("content"), dict) else {}
                            txt = str(content.get("text") or "")
                            if txt:
                                if tool_since:
                                    answer_chunks.clear()
                                    tool_since = False
                                answer_chunks.append(txt)
                                emit(RunEvent(kind="text", text=txt, delta=True))
                        elif kind == "agent_thought_chunk":
                            content = upd.get("content") if isinstance(upd.get("content"), dict) else {}
                            txt = str(content.get("text") or "")
                            if txt:
                                emit(RunEvent(kind="thinking", text=txt, delta=True))
                        elif kind in ("tool_call", "tool_call_update"):
                            tid = str(upd.get("toolCallId") or "")
                            tname = str(upd.get("name") or "tool")
                            targs = upd.get("rawInput") or upd.get("args") or {}
                            if not isinstance(targs, dict):
                                targs = {}
                            tool_since = True
                            if kind == "tool_call":
                                emit(RunEvent(kind="tool", tool_id=tid, text=_describe_tool(tname, targs)))
                            st = str(upd.get("status") or "")
                            if st in ("completed", "failed"):
                                why = denied_reasons.get(tid, "")
                                emit(
                                    RunEvent(
                                        kind="tool_result",
                                        tool_id=tid,
                                        ok=(st == "completed" and not why),
                                        text=why or str(upd.get("output") or "")[:400],
                                    )
                                )
                    elif method == "session/request_permission" and "id" in msg:
                        tcall = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                        tid = str(tcall.get("toolCallId") or "")
                        if req.read_only:
                            ok_perm, reason = _is_readonly_allowed(tcall)
                        else:
                            ok_perm, reason = True, ""
                        if not ok_perm and tid:
                            denied_reasons[tid] = reason
                        rpc.respond(msg["id"], _permission_outcome(params.get("options"), ok_perm))
                    elif method and "id" in msg:
                        rpc.fail(msg["id"], f"Runweld does not implement {method}")
            finally:
                rpc.close("agy ACP stream closed unexpectedly")

        async def cancel_watcher() -> None:
            nonlocal stopped
            if req.cancel_event is None:
                return
            await req.cancel_event.wait()
            stopped = True
            rpc.close("cancelled")
            await terminate_process_group(proc)

        stdout_task = asyncio.create_task(read_stdout())
        stderr_task = asyncio.create_task(read_stderr())
        cancel_task = asyncio.create_task(cancel_watcher())

        try:
            async def drive_acp() -> None:
                nonlocal session_id
                await rpc.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                    },
                    timeout=30.0,
                )
                available_models: list[str] = []
                if session_id:
                    res = await rpc.request("session/resume", {"sessionId": session_id, "cwd": str(req.cwd), "mcpServers": []}, timeout=30.0)
                else:
                    new_params: dict[str, Any] = {"cwd": str(req.cwd), "mcpServers": []}
                    if req.add_dirs:
                        new_params["additionalDirectories"] = list(req.add_dirs)
                    if req.system_prompt:
                        new_params["_meta"] = {"antigravity": {"systemPrompt": {"append": req.system_prompt}}}
                    res = await rpc.request("session/new", new_params, timeout=30.0)
                    session_id = str(res.get("sessionId") or "")
                    if session_id:
                        emit(RunEvent(kind="session", text=session_id))
                models_obj = res.get("models") if isinstance(res.get("models"), dict) else {}
                for item in models_obj.get("availableModels") or []:
                    if isinstance(item, dict) and item.get("modelId"):
                        available_models.append(str(item["modelId"]))

                eff = self.effort_for(req.effort)
                chosen = agy_model_id(req.model, eff, available_models)
                if chosen and session_id:
                    try:
                        await rpc.request("session/set_model", {"sessionId": session_id, "modelId": chosen}, timeout=30.0)
                    except Exception as exc:
                        if available_models and "Available models:" not in str(exc):
                            raise RuntimeError(
                                f"{exc}. Available models: {', '.join(available_models)}"
                            ) from exc
                        raise

                prompt_text = req.prompt
                if req.read_only:
                    prompt_text += "\n\nRead-only mode: file edits and mutating commands are blocked."
                p_res = await rpc.request(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                    timeout=req.timeout_seconds,
                )
                u = p_res.get("usage") if isinstance(p_res.get("usage"), dict) else {}
                usage.add(
                    input_tokens=int(u.get("inputTokens") or 0),
                    output_tokens=int(u.get("outputTokens") or 0) + int(u.get("thoughtTokens") or 0),
                    cached_tokens=int(u.get("cachedReadTokens") or 0),
                )
                emit(
                    RunEvent(
                        kind="usage",
                        data={
                            "input_tokens": usage.input_tokens,
                            "output_tokens": usage.output_tokens,
                            "cached_tokens": usage.cached_tokens,
                        },
                    )
                )

            await asyncio.wait_for(drive_acp(), timeout=req.timeout_seconds)
        except asyncio.TimeoutError:
            timed_out = True
            protocol_error = f"agy timed out after {int(req.timeout_seconds)}s"
        except Exception as exc:
            protocol_error = str(exc)
        finally:
            rpc.close()
            cancel_task.cancel()
            await terminate_process_group(proc)
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

        text = "".join(answer_chunks).strip()
        if stopped:
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, stopped=True, error="Stopped")
        if timed_out:
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, timed_out=True, error=protocol_error)
        if protocol_error:
            err_tail = "\n".join(stderr_lines[-20:]).strip()
            msg = protocol_error if not err_tail else f"{protocol_error}\n{err_tail}"
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, error=msg, exit_code=proc.returncode)
        return RunResult(ok=True, text=text, usage=usage, session_id=session_id, exit_code=proc.returncode)
