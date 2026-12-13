"""OpenAI Codex CLI (`codex exec --json`) runner adapter."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile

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


def codex_args(req: RunRequest, *, last_file: Path, effort: str | None) -> list[str]:
    if req.read_only:
        sandbox = "read-only"
    elif req.full_access:
        sandbox = "danger-full-access"
    else:
        sandbox = "workspace-write"
    if req.resume_session:
        args = ["exec", "resume", "--json", "--skip-git-repo-check", "-c", f'sandbox_mode="{sandbox}"']
    else:
        args = ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "--color", "never", "-C", str(req.cwd), "-s", sandbox]
    if sandbox == "workspace-write":
        args.extend(["-c", "sandbox_workspace_write.network_access=true"])
        if req.add_dirs:
            args.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps(req.add_dirs)}"])
    if req.model:
        args.extend(["-m", req.model.strip()])
    if effort:
        args.extend(["-c", f'model_reasoning_effort="{effort}"'])
    args.extend(["-o", str(last_file)])
    if req.resume_session:
        args.append(req.resume_session)
    args.append("-")
    return args


class CodexRunner(BaseRunner):
    name = "codex"
    binary = "codex"
    capabilities = RunnerCapabilities(
        efforts=("low", "medium", "high", "xhigh"),
        supports_resume=False,
        supports_readonly=True,
    )

    async def run(self, req: RunRequest, on_event: EventCallback | None = None) -> RunResult:
        exe = resolve_binary(self.binary, req.binary_override)
        if not exe:
            return RunResult(ok=False, error=f"`{req.binary_override or self.binary}` not found in PATH")

        effort = self.effort_for(req.effort)
        usage = RunUsage()
        session_id = req.resume_session or ""
        last_message = ""
        errors: list[str] = []
        stderr_lines: list[str] = []
        stopped = False
        timed_out = False

        def emit(ev: RunEvent) -> None:
            if on_event:
                on_event(ev)

        with tempfile.TemporaryDirectory(prefix="runweld-codex-") as td:
            last_file = Path(td) / "last.txt"
            argv = [exe, *codex_args(req, last_file=last_file, effort=effort)]
            prompt = f"{req.system_prompt}\n\n---\n\n{req.prompt}" if req.system_prompt else req.prompt
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(req.cwd),
                    env=clean_subprocess_env(req.env),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=STREAM_LIMIT,
                    start_new_session=True,
                )
            except OSError as exc:
                return RunResult(ok=False, error=f"failed to start codex: {exc}")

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
                    etype = ev.get("type")
                    item = ev.get("item") if isinstance(ev.get("item"), dict) else None
                    if etype == "thread.started":
                        tid = ev.get("thread_id")
                        if isinstance(tid, str) and tid:
                            session_id = tid
                            emit(RunEvent(kind="session", text=tid))
                    elif etype in ("item.started", "item.updated", "item.completed") and item:
                        done = etype == "item.completed"
                        itype = item.get("type")
                        iid = str(item.get("id") or "")
                        if itype == "agent_message" and done:
                            txt = str(item.get("text") or "").strip()
                            if txt:
                                last_message = txt
                                emit(RunEvent(kind="text", text=txt))
                        elif itype == "reasoning" and done:
                            txt = str(item.get("text") or "").strip()
                            if txt:
                                emit(RunEvent(kind="thinking", text=txt[:500]))
                        elif itype == "command_execution":
                            cmd = str(item.get("command") or "").strip()
                            if not done:
                                emit(RunEvent(kind="tool", tool_id=iid, text=f"shell: {cmd.splitlines()[0][:140]}"))
                            else:
                                code = item.get("exit_code")
                                ok_cmd = (code == 0 or code is None) and item.get("status") not in ("failed", "declined")
                                emit(
                                    RunEvent(
                                        kind="tool_result",
                                        tool_id=iid,
                                        ok=ok_cmd,
                                        text=str(item.get("aggregated_output") or "")[:400],
                                    )
                                )
                        elif itype == "file_change" and done:
                            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
                            paths = ", ".join(str(c.get("path") or "") for c in changes if isinstance(c, dict))
                            emit(RunEvent(kind="tool", tool_id=iid, text=f"edit: {paths[:160]}"))
                        elif itype == "error" and done:
                            msg = str(item.get("message") or "codex item error")
                            errors.append(msg)
                            emit(RunEvent(kind="error", text=msg))
                    elif etype == "turn.completed":
                        u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                        usage.add(
                            input_tokens=int(u.get("input_tokens") or 0),
                            output_tokens=int(u.get("output_tokens") or 0) + int(u.get("reasoning_output_tokens") or 0),
                            cached_tokens=int(u.get("cached_input_tokens") or 0),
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
                    elif etype == "turn.failed":
                        err_obj = ev.get("error") if isinstance(ev.get("error"), dict) else {}
                        msg = str(err_obj.get("message") or "turn.failed")
                        errors.append(msg)
                        emit(RunEvent(kind="error", text=msg))
                    elif etype == "error":
                        msg = str(ev.get("message") or "codex error")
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

            text = last_message
            if last_file.is_file():
                try:
                    file_text = last_file.read_text(encoding="utf-8").strip()
                    if file_text:
                        text = file_text
                except OSError:
                    pass

        if stopped:
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, stopped=True, error="Stopped")
        if timed_out:
            return RunResult(
                ok=False,
                text=text,
                usage=usage,
                session_id=session_id,
                timed_out=True,
                error=f"codex timed out after {int(req.timeout_seconds)}s",
            )
        if proc.returncode != 0 or (errors and not text.strip()):
            err_msg = "\n".join([*errors, *stderr_lines[-20:]]).strip() or f"codex exited {proc.returncode}"
            return RunResult(ok=False, text=text, usage=usage, session_id=session_id, error=err_msg, exit_code=proc.returncode)
        return RunResult(ok=True, text=text, usage=usage, session_id=session_id, exit_code=proc.returncode)
