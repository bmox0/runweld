"""Active REST API handlers and async orchestrator bridge for `runweld ui`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Any

from runweld.cli.commands import base as cmd_base
from runweld.cli.commands import build_review, discovery, factory as cmd_factory, judge_finish, spec_plan
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.factory.config import (
    load_effective_project_config,
    load_project_knowledge,
    parse_retention_days,
    read_factory_config,
    read_local_secrets,
    read_project_file,
    write_factory_config,
    write_local_secrets,
    write_project_file,
)
from runweld.factory.models import ProjectRef, TaskRef
from runweld.git_ops.verify import head_sha
from runweld.runners import DEFAULT_REGISTRY, test_runner_connection
from runweld.state import db
from runweld.state.schema import (
    ALL_EXECUTOR_KEYS,
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    NOTE_CAUSES,
    validate_env_files,
    validate_executors,
    validate_workspace_mode,
)
from runweld.state.store import (
    TASK_RUN_FILENAME,
    atomic_write_text,
    effective_task_run,
    load_state,
    read_task_run_toml,
    task_worktree_path,
)


class AsyncOrchestratorRuntime:
    """Runs `TaskOrchestrator` on a dedicated background asyncio event loop thread."""

    def __init__(self) -> None:
        self.orchestrator = TaskOrchestrator()
        self.orchestrator.recover()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="runweld-ui-loop", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    def run_sync(self, coro: Any, *, timeout: float = 60.0) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def submit(self, coro: Any) -> None:
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    def start_task(self, task_ref: TaskRef) -> bool:
        async def _kick() -> bool:
            if self.orchestrator.is_running(task_ref.full_id):
                return False
            self.orchestrator.start_background(task_ref)
            return True

        return bool(self.run_sync(_kick(), timeout=5.0))

    def stop_task(self, task_uid: str) -> bool:
        async def _stop() -> bool:
            return self.orchestrator.stop_task(task_uid)

        return bool(self.run_sync(_stop(), timeout=5.0))

    def running_task_uids(self) -> list[str]:
        return [uid for uid, t in list(self.orchestrator._running.items()) if not t.done()]

    def close(self) -> None:
        for uid in list(self.orchestrator._cancels.keys()):
            self.stop_task(uid)
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)


def resolve_project_by_key(project_key: str) -> ProjectRef:
    if not project_key or "/" not in project_key:
        raise RunweldError("bad-project", f"invalid project key {project_key!r} (expected <factory>/<slug>)")
    fname, slug = project_key.split("/", 1)
    pref = db.get_project_by_key(fname, slug)
    if pref is None:
        raise RunweldError("no-project", f"project {project_key!r} is not linked")
    return pref


def resolve_task_by_key(project_key: str | None, task_id: str) -> TaskRef:
    if project_key:
        pref = resolve_project_by_key(project_key)
        found = db.get_task(pref.id, task_id)
        if found is None:
            raise RunweldError("no-task", f"task {task_id!r} not found in {project_key}")
        return found[0]
    matches = [tref for tref, _st in db.list_tasks() if tref.task_id == task_id]
    if len(matches) != 1:
        raise RunweldError("no-task", f"task {task_id!r} not found or ambiguous")
    return matches[0]


def _run_cli_sync(args: list[str], *, cwd: Path) -> tuple[int, str, str]:
    import os
    import subprocess
    from runweld.guides.loader import package_repo_root
    from runweld.runners.base import clean_subprocess_env

    bin_path = str((package_repo_root() / "bin" / "runweld").resolve())
    overrides: dict[str, str] = {}
    if os.environ.get("RUNWELD_STATE_DIR"):
        overrides["RUNWELD_STATE_DIR"] = os.environ["RUNWELD_STATE_DIR"]
    if os.environ.get("RUNWELD_FACTORIES_DIR"):
        overrides["RUNWELD_FACTORIES_DIR"] = os.environ["RUNWELD_FACTORIES_DIR"]
    env = clean_subprocess_env(overrides or None)
    proc = subprocess.run(
        [bin_path, *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _run_cli_json(args: list[str], *, cwd: Path) -> Any:
    code, out, err = _run_cli_sync([*args, "--json"], cwd=cwd)
    if code != 0:
        raise RunweldError("cli-error", (err or out).strip() or f"command exited {code}")
    return json.loads(out) if out.strip() else {"ok": True}


# ---------------------------------------------------------------------------
# Tools & Runners
# ---------------------------------------------------------------------------

def api_get_tools(runtime: AsyncOrchestratorRuntime) -> dict[str, Any]:
    from runweld.state.schema import utc_now

    probes = runtime.run_sync(DEFAULT_REGISTRY.probe_all(), timeout=15.0)
    git_path = shutil.which("git")
    return {
        "tools": [p.to_dict() for p in probes],
        "runners": DEFAULT_REGISTRY.describe_all(),
        "health": {
            "checked_at": utc_now(),
            "git": {"available": bool(git_path), "path": git_path or "Not found"},
            "api": {"connected": True, "host": "127.0.0.1"},
        },
    }


_PICKER_PROMPTS = {
    "repo": "Select a local Git repository folder",
    "factories_root": "Select the unified directory for Runweld factories",
    "factory": "Select an existing Runweld factory folder",
}


def api_pick_directory(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Open a native local folder picker dialog on macOS."""
    if sys.platform != "darwin":
        raise RunweldError(
            "picker-unavailable",
            "Native folder picker is only available on macOS.",
            "paste or type the local path directly",
        )
    kind = str((body or {}).get("kind") or "repo").strip()
    prompt = _PICKER_PROMPTS.get(kind, _PICKER_PROMPTS["repo"])
    try:
        proc = subprocess.run(
            ["osascript", "-e", f'POSIX path of (choose folder with prompt "{prompt}")'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunweldError(
            "picker-unavailable",
            f"Could not open folder picker: {exc}",
            "paste or type the local repository path directly",
        ) from None
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if "-128" in err or "User canceled" in err:
            return {"ok": True, "cancelled": True, "path": ""}
        raise RunweldError(
            "picker-failed",
            err or "Folder picker did not return a path.",
            "paste or type the local repository path directly",
        )
    chosen = (proc.stdout or "").strip().rstrip("/")
    return {"ok": True, "cancelled": False, "path": chosen}


def api_test_tool(runtime: AsyncOrchestratorRuntime, body: dict[str, Any]) -> dict[str, Any]:
    provider = str(body.get("provider") or "").strip()
    if not provider:
        raise RunweldError("missing-provider", "provider is required")
    return runtime.run_sync(
        test_runner_connection(
            provider,
            model=body.get("model") or None,
            effort=body.get("effort") or None,
        ),
        timeout=65.0,
    )


# ---------------------------------------------------------------------------
# Factory & Project Settings / Env / Knowledge
# ---------------------------------------------------------------------------

def api_get_factory_config(name: str) -> dict[str, Any]:
    fref = db.get_factory(name)
    if fref is None:
        raise RunweldError("no-factory", f"factory {name!r} not found")
    cfg = read_factory_config(fref, required=True)
    assert cfg is not None
    return {"name": fref.name, "path": str(fref.root), "config": cfg}


def api_put_factory_config(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    fref = db.get_factory(name)
    if fref is None:
        raise RunweldError("no-factory", f"factory {name!r} not found")
    existing = read_factory_config(fref, required=True) or {}
    cfg = dict(existing)
    if "executors" in body:
        problems = validate_executors(body["executors"])
        if problems:
            raise RunweldError("bad-executors", "; ".join(problems))
        cfg["executors"] = body["executors"]
    if "profiles" in body:
        raw_profiles = body["profiles"]
        if raw_profiles is None:
            cfg["profiles"] = {}
        else:
            if not isinstance(raw_profiles, dict):
                raise RunweldError("bad-profiles", "profiles must be an object")
            if hasattr(factory_config, "validate_profiles"):
                v_res = factory_config.validate_profiles(raw_profiles)
                if isinstance(v_res, list) and v_res:
                    raise RunweldError("bad-profiles", "; ".join(str(x) for x in v_res))
                cfg["profiles"] = v_res if isinstance(v_res, dict) else raw_profiles
            else:
                cfg["profiles"] = raw_profiles
    if "default_profile" in body:
        dp = body["default_profile"]
        if dp is None or (isinstance(dp, str) and not dp.strip()):
            cfg["default_profile"] = None
        else:
            dp_str = str(dp).strip()
            if hasattr(factory_config, "resolve_profile_executors"):
                dp_str, _ = factory_config.resolve_profile_executors(cfg, dp_str)
            cfg["default_profile"] = dp_str
    elif cfg.get("default_profile") and cfg["default_profile"] not in (cfg.get("profiles") or {}):
        cfg["default_profile"] = None
    if "pipeline" in body:
        pl = body["pipeline"]
        if pl is None:
            cfg.pop("pipeline", None)
        else:
            if not isinstance(pl, dict):
                raise RunweldError("bad-pipeline", "pipeline must be an object")
            out_pl = dict(cfg.get("pipeline") or {})
            if "max_auto_rounds" in pl:
                raw_max = pl["max_auto_rounds"]
                if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 0:
                    raise RunweldError(
                        "bad-pipeline",
                        f"invalid pipeline.max_auto_rounds {raw_max!r} (expected integer >= 0)",
                    )
                out_pl["max_auto_rounds"] = raw_max
            cfg["pipeline"] = out_pl
    if "cleanup" in body or "retention_days" in body:
        cfg["cleanup"] = {"retention_days": parse_retention_days(body)}
    cfg.pop("route", None)
    write_factory_config(fref, cfg)
    return {"ok": True, "name": fref.name, "config": read_factory_config(fref, required=True)}


def api_get_project_config(project_key: str) -> dict[str, Any]:
    pref = resolve_project_by_key(project_key)
    raw = read_project_file(pref, required=True) or {}
    effective = load_effective_project_config(pref, required=True)
    return {
        "project": pref.key,
        "path": str(pref.checkout),
        "raw": raw,
        "effective": effective,
    }


def api_put_project_config(body: dict[str, Any]) -> dict[str, Any]:
    pref = resolve_project_by_key(str(body.get("project") or ""))
    existing = read_project_file(pref, required=True) or {"slug": pref.slug}
    cfg = dict(existing)
    cfg["slug"] = pref.slug

    if "profile" in body:
        raw_prof = body["profile"]
        if raw_prof is None or (isinstance(raw_prof, str) and not raw_prof.strip()):
            cfg.pop("profile", None)
        else:
            prof_str = str(raw_prof).strip()
            fcfg = read_factory_config(pref.factory, required=True) or {}
            if hasattr(factory_config, "resolve_profile_executors"):
                prof_str, _ = factory_config.resolve_profile_executors(fcfg, prof_str)
            cfg["profile"] = prof_str
            if "executors" not in body and isinstance(cfg.get("executors"), dict):
                cfg["executors"] = {
                    k: v for k, v in cfg["executors"].items() if k not in ("primary", "secondary")
                }

    if "executors" in body:
        ex = body["executors"] or {}
        if not isinstance(ex, dict):
            raise RunweldError("bad-executors", "executors must be an object")
        cleaned: dict[str, Any] = {}
        for k, v in ex.items():
            if k not in ALL_EXECUTOR_KEYS:
                raise RunweldError("bad-executors", f"unknown executor key {k!r}")
            if isinstance(v, dict) and any(v.get(f) for f in ("provider", "model", "effort")):
                cleaned[k] = {f: str(v[f]).strip() for f in ("provider", "model", "effort") if v.get(f)}
        cfg["executors"] = cleaned

    if "checks" in body and isinstance(body["checks"], dict):
        ck = body["checks"]
        cfg["checks"] = {
            "phase": [str(x).strip() for x in (ck.get("phase") or []) if str(x).strip()],
            "full": [str(x).strip() for x in (ck.get("full") or []) if str(x).strip()],
            "required": [str(x).strip() for x in (ck.get("required") or []) if str(x).strip()],
            **({"build": str(ck["build"]).strip()} if ck.get("build") else {}),
        }

    if "runtime" in body and isinstance(body["runtime"], dict):
        rt = body["runtime"]
        cfg["runtime"] = {
            "setup": str(rt.get("setup") or ""),
            "port": bool(rt.get("port", False)),
            "data_dir": bool(rt.get("data_dir", False)),
            "workspace": validate_workspace_mode(rt.get("workspace")),
            "env_files": validate_env_files(rt.get("env_files") or []),
            **({"dev": str(rt["dev"]).strip()} if rt.get("dev") else {}),
            **({"url": str(rt["url"]).strip()} if rt.get("url") else {}),
        }

    if "finish" in body and isinstance(body["finish"], dict):
        fn = body["finish"]
        how = str(fn.get("how") or "ff-only")
        if how not in FINISH_MODES:
            raise RunweldError("bad-finish", f"invalid finish.how {how!r}")
        cfg["finish"] = {
            "how": how,
            "target": str(fn.get("target") or "main").strip() or "main",
            "delete_backups": bool(fn.get("delete_backups", True)),
            "delete_branch": bool(fn.get("delete_branch", True)),
        }

    cfg.pop("route", None)
    write_project_file(pref, cfg)
    eff = load_effective_project_config(pref, required=True)
    return {"ok": True, "project": pref.key, "effective": eff}


def api_get_project_env(project_key: str) -> dict[str, Any]:
    pref = resolve_project_by_key(project_key)
    sec = read_local_secrets(pref)
    return {
        "project": pref.key,
        "path": str(pref.local_secrets_path),
        "env": dict(sec.get("env") or {}),
        "accounts": dict(sec.get("accounts") or {}),
        "notes": dict(sec.get("notes") or {}),
    }


def api_put_project_env(body: dict[str, Any]) -> dict[str, Any]:
    pref = resolve_project_by_key(str(body.get("project") or ""))
    env = body.get("env")
    accounts = body.get("accounts")
    notes = body.get("notes")
    if env is not None and not isinstance(env, dict):
        raise RunweldError("bad-env", "env must be a key-value map")
    if accounts is not None and not isinstance(accounts, dict):
        raise RunweldError("bad-accounts", "accounts must be a key-value map")
    path = write_local_secrets(pref, env=env, accounts=accounts, notes=notes)
    return {"ok": True, "project": pref.key, "path": str(path)}


def api_get_project_knowledge(project_key: str) -> dict[str, Any]:
    pref = resolve_project_by_key(project_key)
    kn = load_project_knowledge(pref)
    return {"project": pref.key, **kn}


def api_put_project_knowledge(body: dict[str, Any]) -> dict[str, Any]:
    pref = resolve_project_by_key(str(body.get("project") or ""))
    if "agents_md" in body and body["agents_md"] is not None:
        atomic_write_text(pref.agents_path, str(body["agents_md"]))
    if "lessons_md" in body and body["lessons_md"] is not None:
        atomic_write_text(pref.lessons_path, str(body["lessons_md"]))
    return {"ok": True, "project": pref.key, **load_project_knowledge(pref)}


def api_put_factories_root(body: dict[str, Any]) -> dict[str, Any]:
    if body.get("reset"):
        db.set_factories_root(None)
    else:
        raw = str(body.get("path") or "").strip()
        if not raw:
            raise RunweldError("missing-path", "factories_root path is required (or pass reset: true)")
        db.set_factories_root(Path(raw))
    froot, source = db.get_factories_root()
    return {"ok": True, "factories_root": str(froot), "source": source}


def api_init_factory(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    if not name:
        raise RunweldError("missing-name", "factory name is required")
    args = ["factory", "init", name]
    custom_path = str(body.get("path") or "").strip()
    if custom_path:
        args.append(custom_path)
    primary = body.get("primary") or {}
    secondary = body.get("secondary") or {}
    if isinstance(primary, dict):
        if primary.get("provider"):
            args.extend(["--primary-provider", str(primary["provider"]).strip()])
        if primary.get("model"):
            args.extend(["--primary-model", str(primary["model"]).strip()])
        if primary.get("effort"):
            args.extend(["--primary-effort", str(primary["effort"]).strip()])
    if isinstance(secondary, dict):
        if secondary.get("provider"):
            args.extend(["--secondary-provider", str(secondary["provider"]).strip()])
        if secondary.get("model"):
            args.extend(["--secondary-model", str(secondary["model"]).strip()])
        if secondary.get("effort"):
            args.extend(["--secondary-effort", str(secondary["effort"]).strip()])
    return _run_cli_json(args, cwd=Path.cwd())


def api_clone_factory(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    url = str(body.get("url") or "").strip()
    if not name or not url:
        raise RunweldError("missing-fields", "both factory `name` and `url` are required")
    args = ["factory", "clone", name, url]
    custom_path = str(body.get("path") or "").strip()
    if custom_path:
        args.append(custom_path)
    branch = str(body.get("branch") or "").strip()
    if branch:
        args.extend(["--branch", branch])
    return _run_cli_json(args, cwd=Path.cwd())


def api_add_factory(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    path = str(body.get("path") or "").strip()
    if not name or not path:
        raise RunweldError("missing-fields", "both factory `name` and `path` are required")
    return _run_cli_json(["factory", "add", name, path], cwd=Path.cwd())


def api_link_project(body: dict[str, Any]) -> dict[str, Any]:
    repo_path = Path(str(body.get("path") or "")).expanduser().resolve()
    factory_name = str(body.get("factory") or "").strip()
    slug = str(body.get("slug") or "").strip()
    if not repo_path.is_dir():
        raise RunweldError("bad-path", f"directory does not exist: {repo_path}")
    args = ["project", "link"]
    if factory_name:
        args.extend(["--factory", factory_name])
    if slug:
        args.extend(["--slug", slug])
    res = _run_cli_json(args, cwd=repo_path)
    if isinstance(res, dict) and not res.get("project") and res.get("key"):
        res["project"] = res["key"]
    return res


def api_onboard_project(body: dict[str, Any]) -> dict[str, Any]:
    repo_path = Path(str(body.get("path") or "")).expanduser().resolve()
    factory_name = str(body.get("factory") or "").strip()
    slug = str(body.get("slug") or "").strip()
    if not repo_path.is_dir():
        raise RunweldError("bad-path", f"directory does not exist: {repo_path}")
    args = ["project", "onboard"]
    if factory_name:
        args.extend(["--factory", factory_name])
    if slug:
        args.extend(["--slug", slug])
    for ck in body.get("phase_checks") or []:
        args.extend(["--phase-check", str(ck)])
    for ck in body.get("full_checks") or []:
        args.extend(["--full-check", str(ck)])
    for ck in body.get("required_checks") or []:
        args.extend(["--required-check", str(ck)])
    res = _run_cli_json(args, cwd=repo_path)
    if isinstance(res, dict) and not res.get("project") and res.get("key"):
        res["project"] = res["key"]
    return res


# ---------------------------------------------------------------------------
# Tasks, Chat, Manager, Autonomous Run & Gate Actions
# ---------------------------------------------------------------------------

def api_create_task(runtime: AsyncOrchestratorRuntime, body: dict[str, Any]) -> dict[str, Any]:
    pref = resolve_project_by_key(str(body.get("project") or ""))
    task_id = str(body.get("id") or "").strip()
    goal = str(body.get("goal") or "").strip()
    if not task_id or not goal:
        raise RunweldError("missing-fields", "both `id` and `goal` are required")
    args = ["task", "start", task_id, "-p", pref.key, "--goal", goal]
    if body.get("bug"):
        args.append("--bug")
    if body.get("profile"):
        args.extend(["--profile", str(body["profile"]).strip()])
    if body.get("workspace"):
        args.extend(["--workspace", str(body["workspace"])])
    if body.get("finish_how"):
        args.extend(["--finish-how", str(body["finish_how"])])
    if body.get("finish_target"):
        args.extend(["--finish-target", str(body["finish_target"])])
    res = _run_cli_json(args, cwd=pref.checkout)
    runtime.orchestrator._emit("task.updated", {"task_uid": f"{pref.key}:{task_id}", "task_id": task_id})
    return res


def api_send_chat(runtime: AsyncOrchestratorRuntime, body: dict[str, Any], *, manager: bool = False) -> dict[str, Any]:
    tref = resolve_task_by_key(body.get("project"), str(body.get("task") or ""))
    text = str(body.get("text") or "").strip()
    if not text:
        raise RunweldError("empty-message", "message text is required")
    if manager:
        runtime.submit(runtime.orchestrator.ask_manager(tref, text))
    else:
        runtime.submit(runtime.orchestrator.session_turn(tref, text))
    return {"ok": True, "accepted": True, "task_uid": tref.full_id, "channel": "manager" if manager else "chat"}


def api_run_task(runtime: AsyncOrchestratorRuntime, body: dict[str, Any]) -> dict[str, Any]:
    tref = resolve_task_by_key(body.get("project"), str(body.get("task") or ""))
    started = runtime.start_task(tref)
    return {"ok": True, "started": started, "task_uid": tref.full_id}


def api_stop_task(runtime: AsyncOrchestratorRuntime, body: dict[str, Any]) -> dict[str, Any]:
    tref = resolve_task_by_key(body.get("project"), str(body.get("task") or ""))
    stopped = runtime.stop_task(tref.full_id)
    return {"ok": True, "stopped": stopped, "task_uid": tref.full_id}


def api_get_attempt_log(project_key: str | None, task_id: str, attempt_id: int) -> dict[str, Any]:
    tref = resolve_task_by_key(project_key, task_id)
    attempts = db.list_attempts(tref.pk)
    found = next((a for a in attempts if a["id"] == attempt_id), None)
    if found is None:
        raise RunweldError("no-attempt", f"attempt {attempt_id} not found")
    log_path = Path(found["log_path"]) if found.get("log_path") else None
    text = ""
    if log_path and log_path.is_file():
        text = log_path.read_text(encoding="utf-8", errors="replace")
    return {"attempt": found, "text": text}


def api_task_action(runtime: AsyncOrchestratorRuntime, body: dict[str, Any]) -> dict[str, Any]:
    tref = resolve_task_by_key(body.get("project"), str(body.get("task") or ""))
    action = str(body.get("action") or "").strip()
    st = load_state(tref)
    tree = task_worktree_path(tref, st)
    cwd = tree if tree.is_dir() else tref.project.checkout
    by = str(body.get("by") or "Human").strip() or "Human"
    words = str(body.get("words") or "Approved in Runweld UI").strip() or "Approved in Runweld UI"

    if action == "grill_done":
        result = str(body.get("result") or body.get("words") or "Approved").strip() or "Approved"
        done_words = str(body.get("words") or body.get("result") or "Approved").strip() or "Approved"
        args = ["grill", "done", tref.task_id, "--result", result, "--by", by, "--words", done_words]
        res = _run_cli_json(args, cwd=cwd)
    elif action == "grill_bug_done":
        result = str(body.get("result") or body.get("words") or "Approved").strip() or "Approved"
        done_words = str(body.get("words") or body.get("result") or "Approved").strip() or "Approved"
        args = ["grill", "bug", "done", tref.task_id, "--result", result, "--by", by, "--words", done_words]
        if body.get("command"):
            args.extend(["--command", str(body["command"]).strip()])
        if body.get("artifact"):
            args.extend(["--artifact", str(body["artifact"]).strip()])
        res = _run_cli_json(args, cwd=cwd)
    elif action == "prototype_done":
        result = str(body.get("result") or body.get("words") or "Approved").strip() or "Approved"
        done_words = str(body.get("words") or body.get("result") or "Approved").strip() or "Approved"
        args = ["prototype", "done", tref.task_id, "--result", result, "--by", by, "--words", done_words]
        if body.get("artifact"):
            args.extend(["--artifact", str(body["artifact"]).strip()])
        res = _run_cli_json(args, cwd=cwd)
    elif action == "grill_skip":
        skip_words = str(body.get("words") or body.get("reason") or "Skipped in Runweld UI").strip() or "Skipped in Runweld UI"
        args = ["grill", "skip", tref.task_id, "--by", by, "--words", skip_words]
        if body.get("reason"):
            args.extend(["--reason", str(body["reason"]).strip()])
        res = _run_cli_json(args, cwd=cwd)
    elif action == "prototype_skip":
        skip_words = str(body.get("words") or body.get("reason") or "Skipped in Runweld UI").strip() or "Skipped in Runweld UI"
        args = ["prototype", "skip", tref.task_id, "--by", by, "--words", skip_words]
        if body.get("reason"):
            args.extend(["--reason", str(body["reason"]).strip()])
        res = _run_cli_json(args, cwd=cwd)
    elif action == "spec_approve":
        args = ["spec", "approve", tref.task_id, "--by", by, "--words", words]
        if body.get("none"):
            args.extend(["--none", "--reason", str(body.get("reason") or "No lasting rules change")])
        res = _run_cli_json(args, cwd=cwd)
    elif action == "plan_approve":
        rev_info = _run_cli_json(["plan", "review", tref.task_id], cwd=cwd)
        rev = rev_info["revision"]
        res = _run_cli_json(["plan", "approve", tref.task_id, "--revision", rev, "--by", by, "--words", words], cwd=cwd)
        if body.get("auto_run", True):
            runtime.start_task(tref)
    elif action == "judge_answer":
        ans = str(body.get("text") or "").strip()
        if not ans:
            raise RunweldError("empty-answer", "answer text is required")
        res = _run_cli_json(["judge", "answer", tref.task_id, "--text", ans], cwd=cwd)
        if body.get("auto_run", True):
            runtime.start_task(tref)
    elif action == "note_add":
        text = str(body.get("text") or "").strip()
        cause = str(body.get("cause") or "bug").strip()
        if cause not in NOTE_CAUSES:
            raise RunweldError("bad-cause", f"invalid cause {cause!r}")
        res = _run_cli_json(["human-gate", "note", "add", tref.task_id, "--text", text, "--cause", cause], cwd=cwd)
    elif action == "round_start":
        res = _run_cli_json(["build", "round", "start", tref.task_id], cwd=cwd)
        if body.get("auto_run", True):
            runtime.start_task(tref)
    elif action == "human_gate_accept":
        res = _run_cli_json(["human-gate", "accept", tref.task_id, "--by", by, "--words", words], cwd=cwd)
    elif action == "finish_apply":
        res = _run_cli_json(["finish", "apply", tref.task_id], cwd=tref.project.checkout)
    elif action == "finish_link":
        url = str(body.get("url") or "").strip()
        res = _run_cli_json(["finish", "link", url, tref.task_id], cwd=tref.project.checkout)
    elif action == "finish_confirm":
        res = _run_cli_json(["finish", "confirm", tref.task_id], cwd=tref.project.checkout)
    elif action == "task_cancel":
        runtime.stop_task(tref.full_id)
        res = _run_cli_json(["task", "cancel", tref.task_id, "--by", by, "--reason", str(body.get("reason") or "Cancelled in UI")], cwd=cwd)
    elif action == "handoff":
        res = runtime.run_sync(runtime.orchestrator.generate_handoff(tref, reason="ui"), timeout=180.0)
    elif action == "update_run_toml":
        content = str(body.get("content") or "")
        run_path = tref.task_dir / TASK_RUN_FILENAME
        atomic_write_text(run_path, content)
        # Validate immediately
        read_task_run_toml(tref.task_dir)
        res = {"ok": True, "path": str(run_path)}
    else:
        raise RunweldError("unknown-action", f"unknown task action {action!r}")

    runtime.orchestrator._emit("task.updated", {"task_uid": tref.full_id, "task_id": tref.task_id})
    return res
