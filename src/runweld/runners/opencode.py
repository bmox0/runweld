"""OpenCode CLI (`opencode run --format json`) runner adapter."""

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

_MAJOR_RE = re.compile(r"(\d+)\.\d+\.\d+")

READ_ONLY_BASH: dict[str, str] = {
    "*": "deny",
    "git status*": "allow",
    "git diff*": "allow",
    "git log*": "allow",
    "git show*": "allow",
    "git blame*": "allow",
    "ls*": "allow",
    "rg *": "allow",
    "grep *": "allow",
    "wc *": "allow",
    "runweld next*": "allow",
    "runweld task status*": "allow",
    "runweld spec list*": "allow",
    "runweld spec show*": "allow",
}


def opencode_config_json(read_only: bool, *, no_tools: bool = False) -> str | None:
    if no_tools:
        return json.dumps(
            {
                "permission": {
                    "*": "deny",
                    "edit": "deny",
                    "bash": {"*": "deny"},
                    "read": "deny",
                    "glob": "deny",
                    "grep": "deny",
                    "webfetch": "deny",
                }
            }
        )
    if not read_only:
        return None
    return json.dumps({"permission": {"edit": "deny", "bash": READ_ONLY_BASH}})


def opencode_args(req: RunRequest, *, major: int = 1) -> list[str]:
    if major >= 2:
        args = ["run", "--format", "json", "--auto", "--standalone"]
    else:
        args = ["run", "--format", "json", "--auto", "--dir", str(req.cwd)]
    if req.model:
        args.extend(["-m", req.model.strip()])
    if req.resume_session and not req.no_tools:
        args.extend(["-s", req.resume_session])
    return args


_OPENCODE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:/-]*$")


def parse_opencode_models_output(text: str) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        token = raw_line.strip().split()[0] if raw_line.strip() else ""
        if not token or token in seen or not _OPENCODE_MODEL_RE.match(token):
            continue
        seen.add(token)
        models.append({"id": token, "name": token, "efforts": [], "default_effort": ""})
    return models


def _describe_opencode_tool(tname: str, state: dict[str, Any]) -> str:
    """Format an OpenCode tool_use event with meaningful command/path/query detail."""
    name = (tname or "tool").strip() or "tool"
    inp = state.get("input") if isinstance(state, dict) else None
    if not isinstance(inp, dict):
        inp = {}
    cmd = inp.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return f"{name}: {cmd.strip().splitlines()[0][:140]}"
    for key in ("filePath", "path", "file_path", "pattern", "query", "url", "description"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return f"{name}: {val.strip().splitlines()[0][:140]}"
    title = state.get("title") if isinstance(state, dict) else None
    if isinstance(title, str) and title.strip():
        return f"{name}: {title.strip().splitlines()[0][:140]}"
    return name


class OpencodeRunner(BaseRunner):
    name = "opencode"
    binary = "opencode"
    capabilities = RunnerCapabilities(
        efforts=(),
        supports_resume=True,
        supports_readonly=True,
    )

    def __init__(self) -> None:
        self._major_cache: dict[str, int] = {}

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
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=clean_subprocess_env(),
                start_new_session=True,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            except asyncio.TimeoutError:
                await terminate_process_group(proc)
                return {
                    "ok": False,
                    "provider": self.name,
                    "models": [],
                    "default_model": "",
                    "source": "cli",
                    "error": "opencode models timed out",
                }
            models = parse_opencode_models_output(out_b.decode("utf-8", "replace"))
            if not models:
                err_txt = err_b.decode("utf-8", "replace").strip()
                return {
                    "ok": False,
                    "provider": self.name,
                    "models": [],
                    "default_model": "",
                    "source": "cli",
                    "error": err_txt or "opencode returned no available models",
                }
            return {
                "ok": True,
                "provider": self.name,
                "models": models,
                "default_model": models[0]["id"],
                "source": "cli",
            }
        except OSError as exc:
            return {
                "ok": False,
                "provider": self.name,
                "models": [],
                "default_model": "",
                "source": "cli",
                "error": f"failed to start opencode: {exc}",
            }

    async def _detect_major(self, exe: str, env: dict[str, str]) -> int:
        if exe in self._major_cache:
            return self._major_cache[exe]
        major = 1
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=10.0)
                text = f"{out_b.decode('utf-8', 'replace')}\n{err_b.decode('utf-8', 'replace')}"
                m = _MAJOR_RE.search(text)
                if m:
                    major = int(m.group(1))
            except asyncio.TimeoutError:
                await terminate_process_group(proc)
        except OSError:
            pass
        self._major_cache[exe] = major
        return major

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult:
        exe = resolve_binary(self.binary, req.binary_override)
        if not exe:
            return RunResult(ok=False, error=f"`{req.binary_override or self.binary}` not found in PATH")

        env = clean_subprocess_env(req.env)
        env["PWD"] = str(req.cwd)
        cfg_json = opencode_config_json(req.read_only, no_tools=req.no_tools)
        if cfg_json:
            env["OPENCODE_CONFIG_CONTENT"] = cfg_json
        else:
            env.pop("OPENCODE_CONFIG_CONTENT", None)

        major = await self._detect_major(exe, env)
        argv = [exe, *opencode_args(req, major=major)]
        prompt = f"{req.system_prompt}\n\n---\n\n{req.prompt}" if (req.system_prompt and not req.resume_session) else req.prompt

        usage = RunUsage()
        session_id = req.resume_session or ""
        step_parts: list[str] = []
        last_message = ""
        errors: list[str] = []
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
            return RunResult(ok=False, error=f"failed to start opencode: {exc}")

        notify_spawn(req, proc)
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except OSError:
            pass

        async def read_stderr() -> None:
            while True:
                line = await read_stream_line(proc.stderr)
                if not line:
                    break
                stderr_lines.append(line.decode("utf-8", "replace").rstrip())

        async def read_stdout() -> None:
            nonlocal session_id, last_message
            while True:
                raw = await read_stream_line(proc.stdout)
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    emit(RunEvent(kind="status", text=line))
                    continue
                if not isinstance(ev, dict):
                    continue
                sid = ev.get("sessionID")
                if not session_id and isinstance(sid, str) and sid:
                    session_id = sid
                    emit(RunEvent(kind="session", text=sid))
                etype = ev.get("type")
                part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
                if etype == "step_start":
                    step_parts.clear()
                elif etype == "text":
                    t = str(part.get("text") or "")
                    if t:
                        step_parts.append(t)
                        emit(RunEvent(kind="text", text=t))
                elif etype == "reasoning":
                    t = str(part.get("text") or "")
                    if t:
                        emit(RunEvent(kind="thinking", text=t[:500]))
                elif etype == "tool_use":
                    tname = str(part.get("tool") or "tool")
                    tid = str(part.get("callID") or part.get("id") or "")
                    st = part.get("state") if isinstance(part.get("state"), dict) else {}
                    emit(RunEvent(kind="tool", tool_id=tid, text=_describe_opencode_tool(tname, st)))
                    status = str(st.get("status") or "")
                    if status in ("completed", "error"):
                        out = str(st.get("error") if status == "error" else st.get("output") or "")
                        emit(RunEvent(kind="tool_result", tool_id=tid, ok=(status == "completed"), text=out[:400]))
                elif etype == "step_finish":
                    combined = "\n\n".join(step_parts).strip()
                    if combined:
                        last_message = combined
                    toks = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                    cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
                    usage.add(
                        input_tokens=int(toks.get("input") or 0),
                        output_tokens=int(toks.get("output") or 0) + int(toks.get("reasoning") or 0),
                        cached_tokens=int(cache.get("read") or 0),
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
                elif etype == "error":
                    err_obj = ev.get("error") if isinstance(ev.get("error"), dict) else {}
                    data_obj = err_obj.get("data") if isinstance(err_obj.get("data"), dict) else {}
                    msg = str(data_obj.get("message") or err_obj.get("message") or err_obj.get("name") or "opencode error")
                    errors.append(msg)
                    emit(RunEvent(kind="error", text=msg))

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

        text = (last_message or "\n\n".join(step_parts)).strip()
        if stopped:
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, stopped=True, error="Stopped")
        if timed_out:
            return RunResult(
                ok=False,
                text=text,
                usage=usage,
                session_id=session_id,
                timed_out=True,
                error=f"opencode timed out after {int(req.timeout_seconds)}s",
            )
        if proc.returncode != 0 or (errors and not text):
            err_msg = "\n".join([*errors, *stderr_lines[-20:]]).strip() or f"opencode exited {proc.returncode}"
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, error=err_msg, exit_code=proc.returncode)
        return RunResult(ok=True, text=text, usage=usage, session_id=session_id, exit_code=proc.returncode)
