"""CLI commands for Runweld Inbox v1 management (`runweld inbox ...`)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from runweld.cli.common import emit_data
from runweld.core.inbox import (
    INBOX_ALLOWED_FIELDS,
    INBOX_ATTACHMENT_MODES,
    inbox_contract_schema,
    is_host_inbox_enabled,
    validate_factory_inbox_policy,
)
from runweld.core.models import FactoryRef
from runweld.engine.inbox import (
    DEFAULT_TIMEOUT_SECONDS,
    connect_inbox_host,
    disconnect_inbox_host,
    get_inbox_status,
    probe_inbox_connection,
    sync_inbox_scope,
)
from runweld.engine.supervisor import wake_inbox_daemon
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.state import db
from runweld.state.store import resolve_project_ref, resolve_task_ref


def _resolve_factory(
    factory_name: str | None = None,
    project_slug: str | None = None,
) -> FactoryRef:
    if project_slug:
        pref = resolve_project_ref(factory_name=factory_name, project_slug=project_slug, required=True)
        assert pref is not None
        return pref.factory
    if factory_name:
        fref = db.get_factory(factory_name)
        if fref is None:
            raise RunweldError(
                "no-factory",
                f"factory {factory_name!r} is not registered",
                f"run `runweld factory init {factory_name}` or `runweld factory list`",
            )
        return fref
    pref = resolve_project_ref(required=False)
    if pref is not None:
        return pref.factory
    factories = db.list_factories()
    if len(factories) == 1:
        return factories[0]
    if not factories:
        raise RunweldError(
            "no-factories",
            "no Runweld factories are registered on this machine",
            "run `runweld factory init <name>` or `runweld factory clone <name> <git-url>` first",
        )
    names = ", ".join(f.name for f in factories)
    raise RunweldError(
        "ambiguous-factory",
        f"multiple factories are registered ({names}); specify which one to use",
        "pass `--factory <name>`",
    )


def _parse_fields_args(raw_items: list[str] | None) -> list[str] | None:
    if raw_items is None:
        return None
    fields: list[str] = []
    for raw in raw_items:
        for part in str(raw).split(","):
            name = part.strip()
            if not name:
                continue
            if name not in fields:
                fields.append(name)
    return fields


def _read_token_from_args(args: Any) -> str | None:
    use_stdin = bool(getattr(args, "token_stdin", False))
    env_var = getattr(args, "token_env", None)
    if use_stdin and env_var:
        raise RunweldError(
            "conflicting-options",
            "cannot pass both `--token-stdin` and `--token-env`",
            "choose either `--token-stdin` or `--token-env VAR`",
        )
    if use_stdin:
        raw = sys.stdin.read()
        cleaned = raw.rstrip("\r\n")
        if not cleaned.strip() or "\n" in cleaned or "\r" in cleaned or "\0" in cleaned:
            raise RunweldError(
                "bad-inbox-secret",
                "Inbox bearer token from stdin must be a non-empty single-line string",
                "pipe a single-line bearer token to `--token-stdin`",
            )
        return cleaned.strip()
    if env_var is not None:
        var_name = str(env_var).strip()
        if not var_name:
            raise RunweldError(
                "bad-token-env",
                "`--token-env` requires a non-empty environment variable name",
                "pass `--token-env MY_INBOX_TOKEN`",
            )
        raw = os.environ.get(var_name)
        if raw is None or not raw.strip():
            raise RunweldError(
                "missing-token-env",
                f"environment variable {var_name!r} is not set or empty",
                f"export {var_name}=<token> and retry",
            )
        cleaned = raw.strip()
        if "\n" in cleaned or "\r" in cleaned or "\0" in cleaned:
            raise RunweldError(
                "bad-inbox-secret",
                f"environment variable {var_name!r} must contain a single-line bearer token",
                f"set {var_name} to a single-line token",
            )
        return cleaned
    return None


def _validate_timeout(value: float | None) -> float:
    if value is None:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise RunweldError("bad-timeout", f"invalid timeout {value!r}", "pass a positive number of seconds") from None
    if out <= 0:
        raise RunweldError("bad-timeout", f"--timeout must be > 0, got {out}", "pass a positive number of seconds")
    return out


def _read_code_from_args(args: Any) -> str:
    raw_code = getattr(args, "code", None)
    use_stdin = bool(getattr(args, "code_stdin", False))
    env_var = getattr(args, "code_env", None)
    sources = sum(bool(x) for x in (raw_code is not None, use_stdin, env_var is not None))
    if sources > 1:
        raise RunweldError(
            "conflicting-options",
            "pass only one of `--code`, `--code-stdin`, or `--code-env`",
            "choose one connect code source",
        )
    if sources == 0:
        raise RunweldError(
            "missing-connect-code",
            "a Server Connect Code is required",
            "pass `--code CODE`, `--code-stdin`, or `--code-env VAR`",
        )
    if raw_code is not None:
        cleaned = str(raw_code).strip()
        if not cleaned or "\n" in cleaned or "\r" in cleaned or "\0" in cleaned:
            raise RunweldError(
                "bad-connect-code",
                "Server Connect Code must be a non-empty single-line string",
                "pass a valid 6-digit code from `runweld-inbox host code`",
            )
        return cleaned
    if use_stdin:
        raw = sys.stdin.read().rstrip("\r\n")
        if not raw.strip() or "\n" in raw or "\r" in raw or "\0" in raw:
            raise RunweldError(
                "bad-connect-code",
                "Server Connect Code from stdin must be a non-empty single-line string",
                "pipe a single-line connect code to `--code-stdin`",
            )
        return raw.strip()
    var_name = str(env_var).strip()
    if not var_name:
        raise RunweldError(
            "bad-code-env",
            "`--code-env` requires a non-empty environment variable name",
            "pass `--code-env INBOX_CONNECT_CODE`",
        )
    raw = os.environ.get(var_name)
    if raw is None or not raw.strip():
        raise RunweldError(
            "missing-code-env",
            f"environment variable {var_name!r} is not set or empty",
            f"export {var_name}=<code> and retry",
        )
    cleaned = raw.strip()
    if "\n" in cleaned or "\r" in cleaned or "\0" in cleaned:
        raise RunweldError(
            "bad-connect-code",
            f"environment variable {var_name!r} must contain a single-line connect code",
            f"set {var_name} to a single-line code",
        )
    return cleaned


def cmd_inbox_connect(args: Any) -> int:
    timeout = _validate_timeout(getattr(args, "timeout", None))
    code = _read_code_from_args(args)
    res = connect_inbox_host(
        url=str(getattr(args, "url", "") or ""),
        code=code,
        label=getattr(args, "label", None),
        timeout_seconds=timeout,
    )
    fac_names = [f["name"] for f in (res.get("host", {}).get("factories") or [])]
    lines = [
        f"Connected this Mac to Runweld Inbox (`{res['host_label']}`, id `{res['host_id']}`)",
        f"  url:       {res['url']}",
        f"  factories: {', '.join(fac_names) or '(none registered yet)'}",
        f"  enqueued:  {res['enqueued_active_tasks']} active task(s)",
    ]
    return emit_data(res, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_inbox_disconnect(args: Any) -> int:
    timeout = _validate_timeout(getattr(args, "timeout", None))
    revoke_remote = not bool(getattr(args, "no_remote", False))
    res = disconnect_inbox_host(revoke_remote=revoke_remote, timeout_seconds=timeout)
    lines = ["Disconnected this Mac from Runweld Inbox."]
    if res.get("previous_host_id"):
        lines.append(f"  previous host: {res['previous_host_id']}")
    lines.append(f"  remote revoke: {'ok' if res['remote_revoked'] else ('skipped' if not revoke_remote else 'not confirmed')}")
    if res.get("remote_error"):
        lines.append(f"  remote note:   {res['remote_error']}")
    return emit_data(res, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_inbox_configure(args: Any) -> int:
    fref = _resolve_factory(factory_name=getattr(args, "factory", None))
    fcfg = factory_config.read_factory_config(fref, required=True)
    assert fcfg is not None
    prev_policy = factory_config.parse_factory_inbox(fcfg)

    token = _read_token_from_args(args)

    next_url = getattr(args, "url", None)
    if next_url is None:
        next_url = prev_policy["url"]

    next_recipient = getattr(args, "recipient", None)
    if next_recipient is None:
        next_recipient = prev_policy["recipient"]

    parsed_fields = _parse_fields_args(getattr(args, "fields", None))
    next_fields = list(prev_policy["fields"]) if parsed_fields is None else parsed_fields

    next_attachments = getattr(args, "attachments", None)
    if next_attachments is None:
        next_attachments = prev_policy["attachments"]

    raw_inbox = fcfg.get("inbox")
    had_explicit_enabled = isinstance(raw_inbox, dict) and "enabled" in raw_inbox
    enabled_flag = getattr(args, "enabled", None)
    if enabled_flag is not None:
        next_enabled = bool(enabled_flag)
    elif not had_explicit_enabled and next_url and next_recipient:
        next_enabled = True
    else:
        next_enabled = bool(prev_policy["enabled"])

    candidate: dict[str, Any] = {
        "enabled": next_enabled,
        "fields": next_fields,
        "attachments": next_attachments,
    }
    if next_url is not None:
        candidate["url"] = next_url
    if next_recipient is not None:
        candidate["recipient"] = next_recipient

    validated = validate_factory_inbox_policy(candidate)

    stored_inbox: dict[str, Any] = {
        "enabled": validated["enabled"],
        "fields": list(validated["fields"]),
        "attachments": validated["attachments"],
    }
    if validated["url"] is not None:
        stored_inbox["url"] = validated["url"]
    if validated["recipient"] is not None:
        stored_inbox["recipient"] = validated["recipient"]
    fcfg["inbox"] = stored_inbox

    cfg_path = factory_config.write_factory_config(fref, fcfg)

    token_updated = False
    if token is not None:
        factory_config.write_factory_inbox_secret(fref, token)
        token_updated = True

    token_present = bool(factory_config.read_factory_inbox_secret(fref))

    if validated["enabled"] and token_updated:
        reset_n = db.reset_inbox_outbox_backoff(
            factory_name=fref.name,
            include_paused=True,
            include_failed=False,
        )
        if reset_n > 0:
            wake_inbox_daemon()

    payload = {
        "ok": True,
        "factory": fref.name,
        "enabled": bool(validated["enabled"]),
        "url": validated["url"],
        "recipient": validated["recipient"],
        "fields": list(validated["fields"]),
        "attachments": validated["attachments"],
        "token_present": token_present,
        "token_updated": token_updated,
        "config": str(cfg_path),
    }
    state_label = "enabled" if validated["enabled"] else "disabled"
    token_label = "updated (mode 0600)" if token_updated else ("present" if token_present else "missing")
    lines = [
        f"Configured Inbox for factory `{fref.name}` ({state_label})",
        f"  url:         {validated['url'] or '-'}",
        f"  recipient:   {validated['recipient'] or '-'}",
        f"  fields:      {', '.join(validated['fields']) or '(envelope only)'}",
        f"  attachments: {validated['attachments']}",
        f"  token:       {token_label}",
        f"  config:      {cfg_path}",
    ]
    return emit_data(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_inbox_disable(args: Any) -> int:
    project_arg = getattr(args, "project", None)
    factory_arg = getattr(args, "factory", None)
    clear_token = bool(getattr(args, "clear_token", False))

    if project_arg:
        if clear_token:
            raise RunweldError(
                "conflicting-options",
                "cannot combine `--clear-token` with `--project`",
                "omit `--clear-token` to opt out one project, or omit `--project` to disable the factory and clear its token",
            )
        pref = resolve_project_ref(factory_name=factory_arg, project_slug=project_arg, required=True)
        assert pref is not None
        pcfg = factory_config.read_project_file(pref, required=True)
        assert pcfg is not None
        pcfg["inbox"] = {"enabled": False}
        cfg_path = factory_config.write_project_file(pref, pcfg)
        payload = {
            "ok": True,
            "scope": "project",
            "factory": pref.factory.name,
            "project": pref.key,
            "enabled": False,
            "project_opted_out": True,
            "token_cleared": False,
            "config": str(cfg_path),
        }
        lines = [
            f"Opted out project `{pref.key}` from Inbox publication",
            f"  config: {cfg_path}",
        ]
        return emit_data(payload, as_json=bool(getattr(args, "json", False)), lines=lines)

    fref = _resolve_factory(factory_name=factory_arg)
    fcfg = factory_config.read_factory_config(fref, required=True)
    assert fcfg is not None
    prev_policy = factory_config.parse_factory_inbox(fcfg)
    candidate: dict[str, Any] = {
        "enabled": False,
        "fields": list(prev_policy["fields"]),
        "attachments": prev_policy["attachments"],
    }
    if prev_policy["url"] is not None:
        candidate["url"] = prev_policy["url"]
    if prev_policy["recipient"] is not None:
        candidate["recipient"] = prev_policy["recipient"]
    validated = validate_factory_inbox_policy(candidate)

    stored_inbox: dict[str, Any] = {
        "enabled": False,
        "fields": list(validated["fields"]),
        "attachments": validated["attachments"],
    }
    if validated["url"] is not None:
        stored_inbox["url"] = validated["url"]
    if validated["recipient"] is not None:
        stored_inbox["recipient"] = validated["recipient"]
    fcfg["inbox"] = stored_inbox
    cfg_path = factory_config.write_factory_config(fref, fcfg)

    token_cleared = factory_config.clear_factory_inbox_secret(fref) if clear_token else False
    token_present = bool(factory_config.read_factory_inbox_secret(fref))

    payload = {
        "ok": True,
        "scope": "factory",
        "factory": fref.name,
        "enabled": False,
        "token_cleared": token_cleared,
        "token_present": token_present,
        "config": str(cfg_path),
    }
    lines = [
        f"Disabled Inbox publication for factory `{fref.name}`",
        f"  token:  {'cleared' if token_cleared else ('present' if token_present else 'missing')}",
        f"  config: {cfg_path}",
    ]
    return emit_data(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_inbox_status(args: Any) -> int:
    res = get_inbox_status(factory_name=getattr(args, "factory", None))
    host = res.get("host") or {}
    factories = res["factories"]
    lines: list[str] = []
    if host.get("connected"):
        lines.append(f"Host Inbox: connected ({host.get('host_label') or '-'}, id `{host.get('host_id') or '-'}`)")
        lines.append(f"  url:       {host.get('url') or '-'}")
        if host.get("connected_at"):
            lines.append(f"  connected: {host['connected_at']}")
    else:
        lines.append("Host Inbox: disconnected")
    if host.get("error"):
        lines.append(f"  host error: {host['error']}")

    if not factories:
        lines.append("No Runweld factories registered.")
    else:
        for entry in factories:
            state = "enabled" if entry["enabled"] else "disabled"
            mode_tag = f", mode={entry['mode']}" if entry.get("mode") and entry["mode"] != "none" else ""
            lines.append(f"Factory `{entry['factory']}` ({state}{mode_tag}):")
            lines.append(f"  url:         {entry['url'] or '-'}")
            lines.append(f"  recipient:   {entry['recipient'] or '-'}")
            lines.append(f"  fields:      {', '.join(entry['fields']) or '(envelope only)'}")
            lines.append(f"  attachments: {entry['attachments']}")
            lines.append(f"  token:       {'present' if entry['token_present'] else 'missing'}")
            if entry["opted_out_projects"]:
                lines.append(f"  opted out:   {', '.join(entry['opted_out_projects'])}")
            ob = entry["outbox"]
            lines.append(
                f"  outbox:      pending={ob['pending']} due={ob['due']} "
                f"delivered={ob['delivered']} paused={ob['paused']} failed={ob['failed']}"
            )
            if entry.get("config_error"):
                lines.append(f"  config error: {entry['config_error']}")
            if entry.get("token_error"):
                lines.append(f"  token error:  {entry['token_error']}")
            if entry["recent_errors"]:
                lines.append("  recent errors:")
                for err in entry["recent_errors"]:
                    code = err.get("error_code") or "error"
                    msg = err.get("error") or ""
                    lines.append(
                        f"    - {err['project']}:{err['task_id']} ({err['kind']}, {err['status']}): "
                        f"[{code}] {msg}"
                    )
    return emit_data(res, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_inbox_test(args: Any) -> int:
    timeout = _validate_timeout(getattr(args, "timeout", None))
    factory_arg = getattr(args, "factory", None)
    if factory_arg:
        fref = _resolve_factory(factory_name=factory_arg)
        res = probe_inbox_connection(fref, timeout_seconds=timeout)
        scope_label = f"`{fref.name}`"
    elif is_host_inbox_enabled():
        res = probe_inbox_connection(None, timeout_seconds=timeout)
        scope_label = f"host `{res.get('host_label') or res.get('host_id') or 'mac'}`"
    else:
        fref = _resolve_factory(factory_name=None)
        res = probe_inbox_connection(fref, timeout_seconds=timeout)
        scope_label = f"`{fref.name}`"

    status_word = "OK" if res["ok"] else "FAILED"
    lines = [
        f"Inbox ping ({scope_label}): {status_word}",
        f"  endpoint:  {res['endpoint'] or '-'}",
        f"  token:     {'present' if res['token_present'] else 'missing'}",
    ]
    if res["http_status"] is not None:
        lines.append(f"  status:    HTTP {res['http_status']} ({res['latency_ms']}ms)")
    if res.get("error"):
        code = f"[{res['error_code']}] " if res.get("error_code") else ""
        lines.append(f"  error:     {code}{res['error']}")
    emit_data(res, as_json=bool(getattr(args, "json", False)), lines=lines)
    return 0 if res["ok"] else 1


def cmd_inbox_sync(args: Any) -> int:
    timeout = _validate_timeout(getattr(args, "timeout", None))
    limit = getattr(args, "limit", 200)
    if limit is None:
        limit = 200
    if int(limit) < 1:
        raise RunweldError("bad-limit", f"--limit must be >= 1, got {limit}", "pass a positive integer")

    task_id = getattr(args, "id", None)
    project_arg = getattr(args, "project", None)
    factory_arg = getattr(args, "factory", None)

    if task_id:
        tref = resolve_task_ref(
            factory_name=factory_arg,
            project_slug=project_arg,
            task_id=task_id,
        )
        res = sync_inbox_scope(task_ref=tref, timeout_seconds=timeout, max_items=int(limit))
        scope_label = f"task `{tref.full_id}`"
    elif project_arg:
        pref = resolve_project_ref(factory_name=factory_arg, project_slug=project_arg, required=True)
        assert pref is not None
        res = sync_inbox_scope(project=pref, timeout_seconds=timeout, max_items=int(limit))
        scope_label = f"project `{pref.key}`"
    elif factory_arg:
        fref = _resolve_factory(factory_name=factory_arg)
        res = sync_inbox_scope(factory_name=fref.name, timeout_seconds=timeout, max_items=int(limit))
        scope_label = f"factory `{fref.name}`"
    else:
        res = sync_inbox_scope(timeout_seconds=timeout, max_items=int(limit))
        scope_label = "all factories"

    lines = [
        f"Inbox sync ({scope_label}): {'OK' if res['ok'] else 'INCOMPLETE'}",
        f"  enqueued={res['enqueued']} skipped={res['skipped']} claimed={res['claimed']} "
        f"delivered={res['delivered']} retried={res['retried']} paused={res['paused']} failed={res['failed']}",
    ]
    cat = res.get("catalog_sync")
    if isinstance(cat, dict) and not cat.get("skipped"):
        if cat.get("ok"):
            lines.append(f"  catalog:   synced ({len(cat.get('factories') or [])} factory(ies))")
        else:
            lines.append(f"  catalog:   failed [{cat.get('error_code') or 'error'}] {cat.get('error') or ''}")
    for item in res["results"]:
        if item.get("outcome") != "delivered":
            code = item.get("error_code") or item.get("outcome")
            err = item.get("error") or ""
            lines.append(f"  - {item['project']}:{item['task_id']} ({item['kind']}): [{code}] {err}")
    emit_data(res, as_json=bool(getattr(args, "json", False)), lines=lines)
    return 0 if res["ok"] else 1


def cmd_inbox_schema(args: Any) -> int:
    schema = inbox_contract_schema()
    if bool(getattr(args, "json", False)):
        print(json.dumps(schema, indent=2, ensure_ascii=False))
        return 0
    ep = schema["endpoints"]
    lines = [
        f"Runweld Inbox Ingest Contract v{schema['contract_version']} ({schema['direction']})",
        f"  letter_id:       {schema['letter_id']['format']}",
        f"  host letter_id:  {schema['letter_id']['host_scoped_format']}",
        f"  encoding:        {schema['letter_id']['percent_encoding']}",
        f"  session:         {ep['session']['method']} {ep['session']['path']}",
        f"  final_report:    {ep['final_report']['method']} {ep['final_report']['path']}",
        f"  ping:            {ep['ping']['method']} {ep['ping']['path']}",
        f"  host_pair:       {ep['host_pair']['method']} {ep['host_pair']['path']}",
        f"  host_factories:  {ep['host_factories']['method']} {ep['host_factories']['path']}",
        f"  host_disconnect: {ep['host_disconnect']['method']} {ep['host_disconnect']['path']}",
        f"  fields:          {', '.join(INBOX_ALLOWED_FIELDS)}",
        f"  attachments:     {', '.join(INBOX_ATTACHMENT_MODES)}",
        f"  notify_hints:    {', '.join(schema['notify_hints'])}",
        f"  host file:       {schema['secret_isolation']['host_config_path']} (mode {schema['secret_isolation']['local_token_mode']})",
        f"  token file:      {schema['secret_isolation']['local_token_path']} (mode {schema['secret_isolation']['local_token_mode']})",
    ]
    return emit_data(schema, as_json=False, lines=lines)
