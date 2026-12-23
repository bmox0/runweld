"""Attempt transport cases shared by the fixture and the isolated hc smoke."""

import asyncio
from contextlib import suppress
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from unittest.mock import patch

from cli_helpers import init_state_env, make_repo, git_run

from runweld.errors import RunweldError
from runweld.factory.config import write_local_secrets
from runweld.factory.models import FactoryRef, ProjectRef, TaskRef
from runweld.runners import RunRequest, RunUsage
from runweld.state import db
from runweld.state.schema import SCHEMA_VERSION


def task_fixture(tmp, *, create=True):
    init_state_env(tmp)
    os.environ["RW_HOST_CALLER"] = "from-caller"
    repo = make_repo(tmp) if create else tmp / "project"
    project = ProjectRef(1, FactoryRef("work", tmp), "demo", repo)
    return TaskRef(1, project, "test-worker", "test-worker", tmp / "task", repo)


def attempt_fixture(task, attempt_id):
    return {
        "id": attempt_id, "task_pk": task.pk, "status": "running",
        "provider": "codex", "owner_pid": os.getpid(), "owner_start_token": db.process_start_token(os.getpid()),
    }


async def hc_is_required_and_daemon_notifications_can_reach_herdr(tmp):
    from runweld.engine.herdr import hc_status, notify_herdr
    from runweld.engine.worker import run_worker

    task = task_fixture(tmp)
    provider = request_fixture(task, tmp)
    native = tmp / "herdr"
    native.touch(mode=0o700)
    overrides = {
        "RUNWELD_HC_BIN": str(tmp / "missing-hc"), "RUNWELD_HERDR_BIN": str(native),
    }
    keys = (*overrides, "HERDR_PANE_ID", "RUNWELD_HERDR_TERMINAL")
    previous = {key: os.environ.pop(key, None) for key in keys}
    os.environ.update(overrides)
    try:
        assert hc_status()["backend"] == "hc" and not hc_status()["server_running"]
        try:
            await run_worker(task, attempt_fixture(task, 1), provider, None)
        except RunweldError as exc:
            assert exc.code == "hc-unavailable", exc
        else:
            raise AssertionError("autonomous execution began without hc")
        assert not (tmp / "called").exists()
        args = ["notification", "show", "Attempt failed", "--body", "Read the run log", "--sound", "request"]
        with patch("runweld.engine.herdr._run_bin", return_value=subprocess.CompletedProcess([str(native), *args], 0)) as run_bin:
            assert notify_herdr("Attempt failed", "Read the run log", sound="request")
        run_bin.assert_called_once_with(str(native), args, timeout=3.0)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def provider_fixture(tmp):
    exe = tmp / "fake-codex"
    exe.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys, time
assert os.environ["RW_HOST_CALLER"] == "from-caller"
assert os.environ["RW_HOST_SECRET"] == "fixture-secret-value"
assert sys.stdin.read() == "private prompt"
with pathlib.Path(os.environ["RW_HOST_CALLS"]).open("a") as out:
    out.write("called\\n")
time.sleep(float(os.environ.get("RW_HOST_EMIT_DELAY", "0")))
print(json.dumps({"type": "thread.started", "thread_id": os.environ.get("RW_HOST_SESSION", "worker-session")}), flush=True)
print(os.environ["RW_HOST_SECRET"], flush=True)
time.sleep(float(os.environ.get("RW_HOST_DELAY", "0")))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": os.environ.get("RW_HOST_REPLY", "finished")}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4, "cached_input_tokens": 3}}))
""", encoding="utf-8")
    exe.chmod(0o700)
    return exe


def request_fixture(task, tmp, *, delay=0, create=True):
    provider = provider_fixture(tmp) if create else tmp / "fake-codex"
    return RunRequest(
        "private prompt", task.worktree, binary_override=str(provider), env={
            "RW_HOST_SECRET": "fixture-secret-value", "RW_HOST_CALLS": str(tmp / "called"),
            "RW_HOST_DELAY": str(delay),
        },
    )


async def wait_for(path):
    for _ in range(100):
        if path.exists():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"worker did not write {path}")


async def saved_result_survives_reattachment(tmp):
    rule = "build#live-process-recovery"
    assert importlib.util.find_spec("runweld.engine.worker"), f"[{rule}] an attempt must have a detached worker"
    from runweld.engine.worker import run_worker, worker_name, worker_result_path

    task = task_fixture(tmp)
    attempt = attempt_fixture(task, 1)
    called = tmp / "called"
    req = request_fixture(task, tmp)
    events = []
    result = await run_worker(task, attempt, req, events.append)
    assert result.ok and result.text == "finished", result
    assert result.session_id == "worker-session" and result.usage == RunUsage(12, 4, 3), result
    assert [event.kind for event in events] == ["session", "status", "text", "usage"], events
    path = worker_result_path(task, 1)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = json.loads(path.read_text())
    evidence = (path.parent / "events.jsonl").read_text()
    assert "fixture-secret-value" not in evidence and "[redacted]" in evidence, evidence
    assert not (path.parent / ".request.json").exists()
    hc_dir = Path(os.environ["RUNWELD_STATE_DIR"]) / "fake-hc"
    term_files = sorted(hc_dir.glob("t*.json"))
    assert term_files
    for term_file in term_files:
        terminal_data = term_file.read_text()
        assert all(secret not in terminal_data for secret in ("fixture-secret-value", "private prompt"))
    for out_file in sorted(hc_dir.glob("t*.out")):
        out_data = out_file.read_text()
        assert all(secret not in out_data for secret in ("fixture-secret-value", "private prompt"))
    assert raw["output_head"] == git_run(["rev-parse", "HEAD"], cwd=task.worktree), raw
    assert raw["session_id"] == "worker-session" and raw["usage"]["cached_tokens"] == 3
    assert await run_worker(task, attempt, req, None) == result
    assert called.read_text() == "called\n"
    assert re.fullmatch(r"[a-z0-9_-]{1,32}", worker_name(task, 1))
    assert worker_name(task, 1) != worker_name(task, 2)


async def lost_ack_and_live_reattachment_use_one_provider(tmp):
    """[build#live-process-recovery] Adopt a live launch whose acknowledgement was lost."""
    from runweld.engine import worker
    task = task_fixture(tmp)
    attempt = attempt_fixture(task, 1)
    req = request_fixture(task, tmp, delay=1.5)
    os.environ["RUNWELD_TEST_HC_DROP_ACK"] = "1"
    try:
        launch = asyncio.create_task(worker.run_worker(task, attempt, req, None))
        await wait_for(tmp / "called")
    finally:
        os.environ.pop("RUNWELD_TEST_HC_DROP_ACK")
    launch.cancel()
    with suppress(asyncio.CancelledError):
        await launch
    recovered = await worker.run_worker(task, {**attempt, "owner_pid": -1}, req, None)
    assert recovered.ok and (tmp / "called").read_text() == "called\n", recovered


async def uncertainty_cleans_requests_and_never_retries(tmp):
    from runweld.engine import worker
    task = task_fixture(tmp)
    attempt = attempt_fixture(task, 1)
    req = request_fixture(task, tmp)
    old_start = worker._START_SECONDS
    worker._START_SECONDS = 0.45
    try:
        os.environ["RUNWELD_TEST_HC_DROP_START"] = "1"
        for _ in range(2):
            try:
                await worker.run_worker(task, attempt, req, None)
            except RunweldError as exc:
                assert exc.code == "worker-uncertain" and "could not be confirmed" in str(exc), exc
            else:
                raise AssertionError("an unconfirmed launch reported a result")
            os.environ.pop("RUNWELD_TEST_HC_DROP_START", None)
    finally:
        worker._START_SECONDS = old_start
        os.environ.pop("RUNWELD_TEST_HC_DROP_START", None)
    assert not (tmp / "called").exists()
    assert not (worker.worker_result_path(task, 1).parent / ".request.json").exists()


async def abandoned_launch_removes_private_request_at_timeout(tmp):
    """[run#local-secrets] Reap a dead driver's undispatched request on recovery timeout."""
    from runweld.engine import worker
    from runweld.engine.herdr import hc_status

    task = task_fixture(tmp)
    attempt = attempt_fixture(task, 1)
    req = request_fixture(task, tmp)
    directory = worker.worker_result_path(task, 1).parent
    name = worker.worker_name(task, 1)
    assert worker._reserve(directory, name, task, attempt, req, hc_status())
    request = directory / ".request.json"
    assert request.is_file() and stat.S_IMODE(request.stat().st_mode) == 0o600
    old_start = worker._START_SECONDS
    worker._START_SECONDS = 0.75
    try:
        try:
            await worker.run_worker(task, {**attempt, "owner_pid": -1, "recovered": True}, req, None)
        except RunweldError as exc:
            assert exc.code == "worker-uncertain" and "could not be confirmed" in str(exc), exc
        else:
            raise AssertionError("an abandoned launch returned a result")
        assert not request.exists(), "the private request outlived the recovery timeout"
        assert not (tmp / "called").exists()
    finally:
        worker._START_SECONDS = old_start


async def maintenance_expires_abandoned_requests_with_hc_offline(tmp):
    """[run#local-secrets] Reap expired requests even if an interrupted worker claimed them."""
    from runweld.engine import worker
    from runweld.engine.herdr import hc_status
    from runweld.engine.supervisor import _cleanup_pass

    fixture = task_fixture(tmp)
    db.register_factory("work", tmp)
    project = db.register_project("work", "demo", fixture.worktree)
    task = db.insert_task(project, task_id=fixture.task_id, folder=fixture.folder,
                          task_dir=fixture.task_dir, worktree=fixture.worktree,
                          state={"schema_version": SCHEMA_VERSION})
    req = request_fixture(task, tmp)
    host = hc_status()
    requests = []
    for _ in range(4):
        attempt = db.insert_attempt(task.pk, stage="review", provider="codex", owner_pid=os.getpid())
        attempt_id = attempt["id"]
        directory = worker.worker_result_path(task, attempt_id).parent
        assert worker._reserve(directory, worker.worker_name(task, attempt_id), task, attempt, req, host)
        requests.append(directory / ".request.json")
        if len(requests) != 2:
            db.update_attempt_process(attempt_id, owner_pid=-1)
            db.finish_attempt(attempt_id, status="failed")

    abandoned, live, claimed, linked = requests
    target = tmp / "private-target"
    linked.replace(target)
    linked.symlink_to(target)
    for path in (live, target):
        os.utime(path, (1, 1))
    (claimed.parent / "claim").mkdir(mode=0o700)
    os.environ["RUNWELD_TEST_HC_OFFLINE"] = "1"
    cleaned, cursor = set(), [0]
    try:
        _cleanup_pass(cleaned, cursor)
        assert abandoned.is_file() and claimed.is_file(), "maintenance removed a request before the start window expired"
        for path in (abandoned, claimed):
            os.utime(path, (1, 1))
        _cleanup_pass(cleaned, cursor)
    finally:
        os.environ.pop("RUNWELD_TEST_HC_OFFLINE")
    assert not abandoned.exists(), "periodic maintenance left the expired private request on disk"
    assert not claimed.exists(), "periodic maintenance left the expired claimed request on disk"
    assert live.is_file(), "maintenance removed a live owner's request"
    assert linked.is_symlink() and target.is_file(), "maintenance followed a request symlink"
    assert (abandoned.parent / "reservation.json").is_file()
    assert not (tmp / "called").exists()


async def default_fixtures_ignore_inherited_native_hosts(tmp):
    """[validation#portable-default] Never contact inherited real hosts in default tests."""
    inherited = str(tmp / "operator-binary")
    script = (
        "import os, pathlib; from cli_helpers import clean_env; "
        "assert pathlib.Path(os.environ['RUNWELD_HC_BIN']).name == 'fake_hc.py'; "
        "assert pathlib.Path(clean_env()['RUNWELD_HERDR_BIN']).name == 'disabled-herdr'"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env={**os.environ, "RUNWELD_HC_BIN": inherited, "RUNWELD_HERDR_BIN": inherited},
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, f"fixture helpers retained inherited host overrides: {proc.stderr}"


async def provider_inactivity_and_unavailable_host_preserve_reservation(tmp):
    """[build#recovery-evidence] Retain the provider evidence across a stall and host loss."""
    from runweld.engine import worker
    task = task_fixture(tmp)
    attempt = attempt_fixture(task, 1)
    req = request_fixture(task, tmp, delay=20)
    req.env["RW_HOST_EMIT_DELAY"] = "0.8"
    old_bound = worker._INACTIVITY_SECONDS
    emitted = asyncio.Event()

    def on_event(event):
        if event.kind == "session":
            emitted.set()

    watch = asyncio.create_task(worker.run_worker(task, attempt, req, on_event))
    try:
        await asyncio.wait_for(emitted.wait(), timeout=10)
        worker._INACTIVITY_SECONDS = 0.5
        try:
            await watch
        except RunweldError as exc:
            assert exc.code == "worker-inactive" and "last provider event" in str(exc), exc
        else:
            raise AssertionError("a quiet provider did not hit the inactivity bound")
        os.environ["RUNWELD_TEST_HC_OFFLINE"] = "1"
        try:
            await worker.run_worker(task, attempt, req, None)
        except RunweldError as exc:
            assert exc.code == "hc-unavailable" and "last heartbeat" in str(exc), exc
        else:
            raise AssertionError("an unavailable host reported a result")
    finally:
        worker._INACTIVITY_SECONDS = old_bound
        os.environ.pop("RUNWELD_TEST_HC_OFFLINE", None)
        watch.cancel()
        with suppress(asyncio.CancelledError):
            if not watch.done():
                await watch
        assert worker.request_worker_stop(task, 1)
    stopped = await worker.run_worker(task, attempt, req, None)
    assert stopped.stopped and (tmp / "called").read_text() == "called\n", stopped


async def saved_result_cannot_be_substituted_between_attempts(tmp):
    """[build#recovery-evidence] Refuse a different attempt's output on the same HEAD."""
    from runweld.engine.worker import run_worker, worker_result_path

    task = task_fixture(tmp)
    req = request_fixture(task, tmp)
    req.env["RW_HOST_REPLY"] = '{"verdict":"pass"}'
    await run_worker(task, attempt_fixture(task, 1), req, None)
    req.env["RW_HOST_REPLY"] = '{"verdict":"round"}'
    attempt = attempt_fixture(task, 2)
    await run_worker(task, attempt, req, None)
    source = worker_result_path(task, 1).read_bytes()
    target = worker_result_path(task, 2)
    original = target.read_bytes()
    assert json.loads(source)["output_head"] == json.loads(original)["output_head"]

    os.environ["RUNWELD_TEST_HC_OFFLINE"] = "1"
    try:
        target.write_bytes(source)
        try:
            await run_worker(task, {**attempt, "recovered": True}, req, None)
        except RunweldError as exc:
            assert exc.code == "worker-uncertain" and "identity" in str(exc), exc
        else:
            raise AssertionError("substituted output was accepted using the target worker's ready record")
        raw = json.loads(original)
        for key, wrong_value in (("nonce", "wrong"), ("task_uid", "other:task"), ("attempt_id", 1)):
            changed = {**raw, "identity": {**raw["identity"], key: wrong_value}}
            target.write_text(json.dumps(changed))
            try:
                await run_worker(task, {**attempt, "recovered": True}, req, None)
            except RunweldError as exc:
                assert exc.code == "worker-uncertain" and "identity" in str(exc), exc
            else:
                raise AssertionError(f"result with the wrong {key} was accepted")
        target.write_bytes(original)
        resumed = await run_worker(task, {**attempt, "recovered": True}, req, None)
        assert json.loads(resumed.text) == {"verdict": "round"}
    finally:
        os.environ.pop("RUNWELD_TEST_HC_OFFLINE")
    assert (tmp / "called").read_text() == "called\ncalled\n"


async def numeric_settings_preserve_structured_evidence(tmp):
    """[build#attempt-result] Preserve numeric case IDs and revision strings."""
    from runweld.engine.worker import run_worker, worker_result_path

    task = task_fixture(tmp)
    settings = {"CI": "1", "SHARD_INDEX": "4", "SHARD_COUNT": "2", "HTTP_PORT": "8080", "RETRY_TIMEOUT": "0.25"}
    write_local_secrets(task.project, env=settings)
    req = request_fixture(task, tmp)
    evidence = '{"case":2,"commit":"12ab","index":4,"port":8080,"timeout":0.25}'
    req.env.update({**settings, "RW_HOST_REPLY": evidence})
    attempt = attempt_fixture(task, 1)
    result = await run_worker(task, attempt, req, None)
    assert result.ok and result.text == evidence, "local settings must not change numeric or revision evidence"
    assert json.loads(worker_result_path(task, 1).read_text())["text"] == result.text


async def credentials_stay_out_of_worker_results_and_logs(tmp):
    """[run#local-secrets] Contain credentials in provider text and session data."""
    from runweld.engine.worker import run_worker, worker_result_path

    task = task_fixture(tmp)
    secret = 'local-user-"private"'
    write_local_secrets(task.project, env={"CUSTOM_LOGIN": secret})
    req = request_fixture(task, tmp)
    req.env.update({
        "CUSTOM_LOGIN": secret,
        "RW_HOST_SESSION": "fixture-secret-value",
        "RW_HOST_REPLY": r'{"note":"local-user-\u0022private\u0022","case":1}',
    })
    result = await run_worker(task, attempt_fixture(task, 1), req, None)
    assert not result.ok and "credential" in result.error, "credential-bearing evidence must be refused"
    directory = worker_result_path(task, 1).parent
    for path in directory.iterdir():
        if path.is_file():
            text = path.read_text()
            assert all(value not in text for value in (secret, "local-user-", "fixture-secret-value")), path


async def short_local_credential_stays_out_of_worker_evidence(tmp):
    """[run#local-secrets] Protect short local credentials even with custom names."""
    from runweld.engine.worker import run_worker, worker_result_path

    task = task_fixture(tmp)
    write_local_secrets(task.project, env={"CUSTOM_LOGIN": "1", "TEST_PIN": "7"})
    req = request_fixture(task, tmp)
    req.env.update({"CUSTOM_LOGIN": "1", "TEST_PIN": "7"})
    for attempt_id, reply in enumerate((r'{"note":"login \u0031"}', '{"code":7}'), start=1):
        req.env["RW_HOST_REPLY"] = reply
        result = await run_worker(task, attempt_fixture(task, attempt_id), req, None)
        assert not result.ok and not result.text and "credential" in result.error, "a short credential escaped redaction"
        directory = worker_result_path(task, attempt_id).parent
        lines = (directory / "events.jsonl").read_text().splitlines()
        assert all(reply != json.loads(line)["text"] for line in lines), "the event log retained a credential"


def prepare_applied_column():
    with db.transaction() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_attempts)")}
        if "applied_at" not in columns:
            conn.execute("ALTER TABLE task_attempts ADD COLUMN applied_at TEXT")


async def cleanup_waits_for_a_committed_application_and_verified_exit(tmp):
    rule = "build#attempt-result"
    from runweld.engine import worker
    assert hasattr(worker, "cleanup_applied_worker"), f"[{rule}] applied attempts must release successful terminals"

    init_state_env(tmp)
    os.environ["RW_HOST_CALLER"] = "from-caller"
    repo = make_repo(tmp)
    db.register_factory("work", tmp)
    project = db.register_project("work", "demo", repo)
    task = db.insert_task(project, task_id="clean", folder="clean", task_dir=tmp / "task", worktree=repo, state={})
    attempt = db.insert_attempt(task.pk, stage="build", provider="codex", owner_pid=os.getpid())
    req = RunRequest("private prompt", repo, binary_override=str(provider_fixture(tmp)), env={
        "RW_HOST_SECRET": "fixture-secret-value", "RW_HOST_CALLS": str(tmp / "called"),
    })
    os.environ["RUNWELD_TEST_HC_EXIT_DELAY"] = "2"
    try:
        result = await worker.run_worker(task, attempt, req, None)
    finally:
        os.environ.pop("RUNWELD_TEST_HC_EXIT_DELAY")
    assert result.ok, result
    hc_dir = Path(os.environ["RUNWELD_STATE_DIR"]) / "fake-hc"
    ready_data = json.loads(worker.worker_result_path(task, attempt["id"]).with_name("ready.json").read_text())
    terminal_path = hc_dir / f"{ready_data['address']}.json"
    terminal = json.loads(terminal_path.read_text())
    parent_addr = terminal.get("parent")
    assert parent_addr, terminal
    root_terminal = json.loads((hc_dir / f"{parent_addr}.json").read_text())
    assert root_terminal["labels"]["herdr.space"] == "runweld"
    assert root_terminal["labels"]["herdr.tab"] == f"tab-{worker.herdr_terminal_name(task)}"
    assert "herdr.space" not in terminal["labels"]
    assert terminal["labels"]["runweld.tab"] == f"tab-{worker.herdr_terminal_name(task)}"
    assert terminal["labels"]["runweld.task"] == task.full_id
    assert not worker.cleanup_applied_worker(task, attempt["id"]) and terminal_path.exists()
    db.finish_attempt(attempt["id"])
    prepare_applied_column()
    with db.transaction() as conn:
        conn.execute("UPDATE task_attempts SET applied_at = 'applied' WHERE id = ?", (attempt["id"],))
        assert not worker.cleanup_applied_worker(task, attempt["id"]) and terminal_path.exists()

    incorrect = {**terminal, "labels": {**terminal["labels"], "runweld.worker": "unrelated"}}
    terminal_path.write_text(json.dumps(incorrect))
    assert not worker.cleanup_applied_worker(task, attempt["id"]) and terminal_path.exists()
    terminal_path.write_text(json.dumps(terminal))
    assert worker.cleanup_applied_worker(task, attempt["id"])
    assert not terminal_path.exists()
    assert worker.cleanup_applied_worker(task, attempt["id"])
    assert worker.worker_result_path(task, attempt["id"]).is_file()


async def launch_for_smoke(tmp, hc_bin):
    from runweld.engine.worker import run_worker

    os.environ["RUNWELD_HC_BIN"] = hc_bin
    task = task_fixture(tmp, create=False)
    await run_worker(task, attempt_fixture(task, 1), request_fixture(task, tmp, delay=3, create=False), None)


async def isolated_hc_smoke(tmp, hc_bin):
    from runweld.engine.herdr import hc_get_terminal, hc_terminal_alive
    from runweld.engine.worker import cleanup_applied_worker, request_worker_stop, run_worker, worker_name

    for key in ("HC_TERMINAL_ID", "HC_TERMINAL_SOCKET"):
        os.environ.pop(key, None)
    os.environ.update({
        "RUNWELD_HC_BIN": hc_bin,
        "HC_SESSION": f"rw11-smoke-{os.getpid()}",
        "HC_SOCKET": str(tmp / "core.sock"),
        "HC_RUNTIME": str(tmp / "runtime"),
        "XDG_CONFIG_HOME": str(tmp / "config"),
        "XDG_STATE_HOME": str(tmp / "state"),
        "XDG_RUNTIME_DIR": str(tmp / "runtime"),
    })
    for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        Path(os.environ[key]).mkdir(mode=0o700)

    def hc(*args, check=True):
        return subprocess.run([hc_bin, *args], text=True, capture_output=True, check=check, timeout=10)

    task = task_fixture(tmp)
    db.register_factory(task.project.factory.name, tmp)
    project = db.register_project(task.project.factory.name, task.project.slug, task.worktree)
    task = db.insert_task(
        project, task_id=task.task_id, folder=task.folder, task_dir=task.task_dir, worktree=task.worktree, state={},
    )
    row = db.insert_attempt(task.pk, stage="build", provider="codex", owner_pid=os.getpid())
    assert row["id"] == 1
    req = request_fixture(task, tmp)
    try:
        hc("server", "start", "--json")
        assert (tmp / "core.sock").is_socket(), "isolated hc socket was not created"
        with subprocess.Popen([sys.executable, "-B", __file__, "--launch", str(tmp), hc_bin]) as owner:
            await wait_for(tmp / "called")
            assert hc_terminal_alive(hc_bin, worker_name(task, 1))
            owner.kill()
            owner.wait(timeout=5)
            adopted = await run_worker(task, {**attempt_fixture(task, 1), "owner_pid": owner.pid}, req, None)
        assert adopted.ok and adopted.session_id == "worker-session", adopted
        screen = hc("read", worker_name(task, 1)).stdout
        assert "Runweld worker started." in screen and "Result saved." in screen, screen
        assert all(secret not in screen for secret in ("private prompt", "fixture-secret-value")), screen
        db.finish_attempt(1)
        prepare_applied_column()
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET applied_at = 'applied' WHERE id = 1")
        assert cleanup_applied_worker(task, 1)
        assert hc_get_terminal(hc_bin, worker_name(task, 1)) is None
        second = asyncio.create_task(run_worker(task, attempt_fixture(task, 2), request_fixture(task, tmp, delay=20), None))
        for _ in range(100):
            if (tmp / "called").read_text().count("called") == 2:
                break
            await asyncio.sleep(0.05)
        assert request_worker_stop(task, 2)
        assert (await asyncio.wait_for(second, timeout=5)).stopped
        assert (tmp / "called").read_text() == "called\ncalled\n"
        print(f"{hc('--version').stdout.strip()} isolated smoke passed")
    finally:
        hc("server", "stop", "--json", check=False)


async def hc_autostarts_on_clean_run_and_keeps_hc_status_readonly(tmp):
    from runweld.engine.herdr import ensure_hc_running, hc_status
    from runweld.engine.supervisor import require_hc

    state_file = tmp / "hc-state.json"
    calls_log = tmp / "hc-calls.log"
    fake_hc = tmp / "controllable-hc"
    fake_hc.write_text(f"""#!{sys.executable}
import json, pathlib, sys, time

state_path = pathlib.Path({str(state_file)!r})
calls_path = pathlib.Path({str(calls_log)!r})
args = sys.argv[1:]
with calls_path.open("a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\\n")

cfg = json.loads(state_path.read_text(encoding="utf-8"))
if args[:2] == ["server", "status"]:
    ready_at = cfg.get("ready_at", 0.0)
    if cfg.get("running") and time.monotonic() >= ready_at:
        print(json.dumps({{"core": {{"id": cfg.get("core_id", "autostart-core"), "name": "test-local"}}, "version": "0.1.23"}}))
        sys.exit(0)
    sys.exit(1)

if args[:2] == ["server", "start"]:
    mode = cfg.get("start_mode", "ok")
    if mode == "fail":
        print(cfg.get("start_stderr", "socket bind failed"), file=sys.stderr)
        sys.exit(1)
    if mode == "race":
        cfg["running"] = True
        cfg["ready_at"] = 0.0
        state_path.write_text(json.dumps(cfg), encoding="utf-8")
        print("already running", file=sys.stderr)
        sys.exit(1)
    cfg["running"] = True
    cfg["ready_at"] = time.monotonic() + float(cfg.get("delay", 0.0))
    state_path.write_text(json.dumps(cfg), encoding="utf-8")
    sys.exit(0)

sys.exit(2)
""", encoding="utf-8")
    fake_hc.chmod(0o700)

    def set_state(**kwargs):
        state_file.write_text(json.dumps(kwargs), encoding="utf-8")

    def read_calls():
        return calls_log.read_text(encoding="utf-8").splitlines() if calls_log.is_file() else []

    previous = os.environ.get("RUNWELD_HC_BIN")
    os.environ["RUNWELD_HC_BIN"] = str(fake_hc)
    try:
        # 1. hc_status() is strictly read-only when stopped
        set_state(running=False, start_mode="ok", delay=0.15)
        st = hc_status()
        assert st["available"] is True and st["server_running"] is False, st
        assert all(not line.startswith("server start") for line in read_calls()), read_calls()

        # 2. ensure_hc_running() starts stopped hc and polls until ready
        calls_log.unlink(missing_ok=True)
        started = ensure_hc_running()
        assert started["server_running"] is True and started["core_id"] == "autostart-core", started
        calls = read_calls()
        assert calls.count("server start") == 1, calls
        assert calls.count("server status --json") >= 2, calls

        # 3. Already running -> immediate return without calling server start again
        calls_log.unlink(missing_ok=True)
        again = ensure_hc_running()
        assert again["server_running"] is True
        assert read_calls() == ["server status --json"], read_calls()

        # 4. Concurrent start race: server start exits 1 while another starter brought it up
        set_state(running=False, start_mode="race", core_id="raced-core")
        calls_log.unlink(missing_ok=True)
        raced = ensure_hc_running()
        assert raced["server_running"] is True and raced["core_id"] == "raced-core", raced
        assert read_calls().count("server start") == 1

        # 5. Failing server start surfaces actionable stderr detail in hc-unavailable
        set_state(running=False, start_mode="fail", start_stderr="socket bind failed: permission denied")
        calls_log.unlink(missing_ok=True)
        try:
            require_hc()
        except RunweldError as exc:
            assert exc.code == "hc-unavailable", exc
            assert "socket bind failed: permission denied" in str(exc), exc
        else:
            raise AssertionError("failing hc server start did not raise hc-unavailable")

        # 5b. server start exits 0 but server never becomes ready -> hc-unavailable after ready timeout
        from runweld.engine import herdr as herdr_mod

        set_state(running=False, start_mode="ok", delay=30.0)
        calls_log.unlink(missing_ok=True)
        with patch.object(herdr_mod, "_HC_READY_TIMEOUT", 0.05), patch.object(herdr_mod, "_HC_POLL_INTERVAL", 0.01):
            try:
                require_hc()
            except RunweldError as exc:
                assert exc.code == "hc-unavailable" and "did not become ready" in str(exc), exc
            else:
                raise AssertionError("unready hc server did not raise hc-unavailable")

        # 6. Missing hc binary still raises hc-unavailable
        try:
            require_hc(str(tmp / "missing-hc"))
        except RunweldError as exc:
            assert exc.code == "hc-unavailable", exc
        else:
            raise AssertionError("missing hc binary did not raise hc-unavailable")
    finally:
        if previous is None:
            os.environ.pop("RUNWELD_HC_BIN", None)
        else:
            os.environ["RUNWELD_HC_BIN"] = previous


async def hc_autostart_blocked_when_unresolved_running_worker_exists(tmp):
    from runweld.engine.runner import TaskOrchestrator
    from runweld.engine.supervisor import has_unresolved_hc_worker, run_supervised, stop_daemon
    from runweld.state.schema import initial_task_state
    from runweld.state.store import sha256_text

    init_state_env(tmp)
    repo = make_repo(tmp)
    db.register_factory("work", tmp)
    project = db.register_project("work", "demo", repo)
    task_dir = tmp / "task-guard"
    task_dir.mkdir(parents=True, exist_ok=True)
    spec_text = "# Spec\n\n## Why\nTest.\n\n## Spec\nnone\n"
    (task_dir / "spec.md").write_text(spec_text, encoding="utf-8")
    plan_text = "# Guard Plan\n\n## Phases\n\n### Phase 1: Core\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Works — you check\n"
    (task_dir / "plan.md").write_text(plan_text, encoding="utf-8")
    (task_dir / "summary.md").write_text("One phase plan ready for approval.\n", encoding="utf-8")
    head = git_run(["rev-parse", "HEAD"], cwd=repo)
    executor = {"provider": "codex", "model": "fixture"}
    state = initial_task_state(
        task_id="guard-task", folder="guard-task", goal="Verify autostart guard", bug=False,
        branch="main", base=head, worktree=str(repo),
        run_config={"tiers": {"primary": executor, "secondary": executor}, "finish": {"how": "ff-only"}},
    )
    state["stage"] = "plan"
    state["spec"]["status"] = "checked"
    state["spec"]["none"] = True
    state["spec"]["checked_digest"] = sha256_text(spec_text)
    state["plan"]["status"] = "compiled"
    state["plan"]["compiled_digest"] = sha256_text(plan_text)
    task = db.insert_task(project, task_id="guard-task", folder="guard-task", task_dir=task_dir, worktree=repo, state=state)

    state_file = tmp / "hc-guard-state.json"
    calls_log = tmp / "hc-guard-calls.log"
    fake_hc = tmp / "guard-hc"
    fake_hc.write_text(f"""#!{sys.executable}
import json, pathlib, sys

state_path = pathlib.Path({str(state_file)!r})
calls_path = pathlib.Path({str(calls_log)!r})
args = sys.argv[1:]
with calls_path.open("a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\\n")

cfg = json.loads(state_path.read_text(encoding="utf-8"))
if args[:2] == ["server", "status"]:
    if cfg.get("running"):
        print(json.dumps({{"core": {{"id": "guard-core", "name": "test-local"}}, "version": "0.1.23"}}))
        sys.exit(0)
    sys.exit(1)
if args[:2] == ["server", "start"]:
    cfg["running"] = True
    state_path.write_text(json.dumps(cfg), encoding="utf-8")
    sys.exit(0)
sys.exit(2)
""", encoding="utf-8")
    fake_hc.chmod(0o700)

    def reset_hc(running=False):
        state_file.write_text(json.dumps({"running": running}), encoding="utf-8")
        calls_log.unlink(missing_ok=True)

    def read_calls():
        return calls_log.read_text(encoding="utf-8").splitlines() if calls_log.is_file() else []

    previous = os.environ.get("RUNWELD_HC_BIN")
    os.environ["RUNWELD_HC_BIN"] = str(fake_hc)
    try:
        # Insert an unresolved running hc worker reservation
        attempt = db.insert_attempt(
            task.pk, stage="plan", role="planner", subkey="plan-draft", provider="codex", status="running",
            assignment={"version": 11, "schema": "planner_turn", "scope": "s", "subkey": "plan-draft", "before_head": head},
        )
        assert has_unresolved_hc_worker(task) is True

        # 1. run_supervised MUST NOT auto-start hc while unresolved running reservation exists
        reset_hc(running=False)
        try:
            run_supervised(task, detach=True)
        except RunweldError as exc:
            assert exc.code == "hc-unavailable", exc
        else:
            raise AssertionError("run_supervised auto-started hc despite unresolved running worker reservation")
        assert "server start" not in read_calls(), read_calls()

        # 2. drive_task MUST NOT auto-start hc while unresolved running reservation exists
        reset_hc(running=False)
        try:
            await TaskOrchestrator().drive_task(task)
        except RunweldError as exc:
            assert exc.code == "hc-unavailable", exc
        else:
            raise AssertionError("drive_task auto-started hc despite unresolved running worker reservation")
        assert "server start" not in read_calls(), read_calls()

        # 3. Once the reservation is no longer running, a clean run auto-starts hc cleanly
        db.finish_attempt(attempt["id"], status="stopped", error="stopped by user")
        assert has_unresolved_hc_worker(task) is False
        reset_hc(running=False)
        res = run_supervised(task, detach=False)
        assert res["ok"] is True and res["outcome"] == "waiting_human", res
        assert read_calls().count("server start") == 1, read_calls()
    finally:
        stop_daemon()
        if previous is None:
            os.environ.pop("RUNWELD_HC_BIN", None)
        else:
            os.environ["RUNWELD_HC_BIN"] = previous


if __name__ == "__main__":
    if sys.argv[1:2] == ["--launch"]:
        asyncio.run(launch_for_smoke(Path(sys.argv[2]), sys.argv[3]))
    elif sys.argv[1:2] == ["--real-hc"]:
        with tempfile.TemporaryDirectory(prefix="rw11-smoke-", dir="/tmp") as directory:
            asyncio.run(isolated_hc_smoke(Path(directory).resolve(), sys.argv[2]))
    else:
        for case in (
            hc_is_required_and_daemon_notifications_can_reach_herdr,
            hc_autostarts_on_clean_run_and_keeps_hc_status_readonly,
            hc_autostart_blocked_when_unresolved_running_worker_exists,
            saved_result_survives_reattachment,
            lost_ack_and_live_reattachment_use_one_provider,
            uncertainty_cleans_requests_and_never_retries, provider_inactivity_and_unavailable_host_preserve_reservation,
            abandoned_launch_removes_private_request_at_timeout, maintenance_expires_abandoned_requests_with_hc_offline,
            default_fixtures_ignore_inherited_native_hosts, saved_result_cannot_be_substituted_between_attempts,
            numeric_settings_preserve_structured_evidence, credentials_stay_out_of_worker_results_and_logs,
            short_local_credential_stays_out_of_worker_evidence,
            cleanup_waits_for_a_committed_application_and_verified_exit,
        ):
            with tempfile.TemporaryDirectory(prefix="rw11-host-") as directory:
                asyncio.run(case(Path(directory).resolve()))
