"""OpenAI Codex CLI (`codex exec --json`) runner adapter."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import tomllib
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


def codex_args(req: RunRequest, *, last_file: Path, effort: str | None) -> list[str]:
    if req.read_only or req.no_tools:
        sandbox = "read-only"
    elif req.full_access:
        sandbox = "danger-full-access"
    else:
        sandbox = "workspace-write"
    if req.resume_session and not req.no_tools:
        args = ["-a", "never", "exec", "resume", "--json", "--skip-git-repo-check", "-c", f'sandbox_mode="{sandbox}"']
    else:
        args = ["-a", "never", "exec", "--json", "--skip-git-repo-check", "--color", "never", "-C", str(req.cwd), "-s", sandbox]
        if not req.persist_session or req.no_tools:
            args.append("--ephemeral")
    if sandbox == "workspace-write":
        args.extend(["-c", "sandbox_workspace_write.network_access=true"])
        if req.add_dirs:
            args.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps(req.add_dirs)}"])
    if req.model:
        args.extend(["-m", req.model.strip()])
    if effort:
        args.extend(["-c", f'model_reasoning_effort="{effort}"'])
    args.extend(["-o", str(last_file)])
    if req.resume_session and not req.no_tools:
        args.extend(["--", req.resume_session])
    args.append("-")
    return args


def _codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME")
    return Path(raw).expanduser() if raw else (Path.home() / ".codex")


def _read_codex_default_model(home: Path) -> str:
    cfg = home / "config.toml"
    if not cfg.is_file():
        return ""
    try:
        data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        val = data.get("model")
        return str(val).strip() if isinstance(val, str) else ""
    except (OSError, tomllib.TOMLDecodeError):
        return ""


def parse_codex_models_cache(data: dict[str, Any], *, default_model: str = "") -> tuple[list[dict[str, Any]], str]:
    """Parse Codex `models_cache.json` (or `model/list` payload) into normalized model records."""
    raw = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raw = data.get("data") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return [], ""

    visible = [m for m in raw if isinstance(m, dict) and str(m.get("visibility") or "list").lower() != "hide"]
    source_list = visible or [m for m in raw if isinstance(m, dict)]

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in source_list:
        mid = str(item.get("slug") or item.get("id") or item.get("model") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        name = str(item.get("display_name") or item.get("displayName") or item.get("name") or mid).strip()
        raw_levels = item.get("supported_reasoning_levels") or item.get("supportedReasoningEfforts") or []
        efforts: list[str] = []
        if isinstance(raw_levels, list):
            for lv in raw_levels:
                eff = str(lv.get("effort") or lv.get("reasoningEffort") or "").strip().lower() if isinstance(lv, dict) else str(lv).strip().lower()
                if eff and eff not in efforts:
                    efforts.append(eff)
        def_eff = str(item.get("default_reasoning_level") or item.get("defaultReasoningEffort") or "").strip().lower()
        if def_eff and efforts and def_eff not in efforts:
            def_eff = efforts[0]
        models.append(
            {
                "id": mid,
                "name": name,
                "efforts": efforts,
                "default_effort": def_eff,
            }
        )

    chosen_default = default_model if default_model in seen else (models[0]["id"] if models else "")
    return models, chosen_default


class CodexRunner(BaseRunner):
    name = "codex"
    binary = "codex"
    capabilities = RunnerCapabilities(
        efforts=("low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
        supports_resume=True,
        supports_readonly=True,
    )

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
        home = _codex_home()
        default_model = _read_codex_default_model(home)
        cache_path = home / "models_cache.json"
        if cache_path.is_file():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                models, chosen = parse_codex_models_cache(raw, default_model=default_model)
                if models:
                    return {
                        "ok": True,
                        "provider": self.name,
                        "models": models,
                        "default_model": chosen,
                        "source": "models_cache.json",
                    }
            except (OSError, json.JSONDecodeError):
                pass

        # Fallback: query `codex app-server --stdio` model/list
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "app-server",
                "--stdio",
                cwd=tempfile.gettempdir(),
                env=clean_subprocess_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                start_new_session=True,
            )
        except OSError as exc:
            return {
                "ok": False,
                "provider": self.name,
                "models": [],
                "default_model": "",
                "source": "app-server",
                "error": f"failed to start codex: {exc}",
            }

        assert proc.stdin is not None and proc.stdout is not None
        try:
            async def rpc_call(rid: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                while True:
                    line = await asyncio.wait_for(read_stream_line(proc.stdout), timeout=15.0)
                    if not line:
                        raise RuntimeError("codex app-server closed stdout")
                    try:
                        msg = json.loads(line.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == rid:
                        if msg.get("error"):
                            raise RuntimeError(str(msg["error"]))
                        res = msg.get("result")
                        return res if isinstance(res, dict) else {}

            await rpc_call(1, "initialize", {"clientInfo": {"name": "runweld", "version": "1.0"}})
            res = await rpc_call(2, "model/list", {})
            models, chosen = parse_codex_models_cache(res, default_model=default_model)
            if not models:
                return {
                    "ok": False,
                    "provider": self.name,
                    "models": [],
                    "default_model": "",
                    "source": "app-server",
                    "error": "codex returned no available models (check `codex login`)",
                }
            return {
                "ok": True,
                "provider": self.name,
                "models": models,
                "default_model": chosen,
                "source": "app-server",
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider": self.name,
                "models": [],
                "default_model": "",
                "source": "app-server",
                "error": str(exc) or "could not query codex models",
            }
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            await terminate_process_group(proc)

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
                                first_line = cmd.splitlines()[0][:320] if cmd else ""
                                emit(RunEvent(kind="tool", tool_id=iid, text=f"shell: {first_line}"))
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
                            emit(RunEvent(kind="tool", tool_id=iid, text=f"edit: {paths[:320]}"))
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
