"""Five real Runweld runs under combined load [build#fifo-admission] [ui#bounded-observation]."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Event
import time
from urllib.parse import urlencode, urlsplit

from runweld.state import db
from runweld.state.repos.resource_slots import slot_snapshot
from cli_helpers import BIN_RUNWELD, clean_env, complete_clarify, init_state_env, make_repo, satisfy_baseline, stop_test_runtime, write_run_contract


def cli(cwd, *args, check=True):
    result = subprocess.run([str(BIN_RUNWELD), *args], cwd=cwd, env=clean_env(), capture_output=True,
                            text=True, timeout=35)
    if check:
        assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result


def cli_json(cwd, *args):
    return json.loads(cli(cwd, *args, "--json").stdout)


def prepare(repo, number, phases, check_commands):
    task_id = f"task-{number}"
    started = cli_json(repo, "task", "start", task_id, "--goal", "Write fixture files")
    task_dir = Path(started["task_dir"])
    complete_clarify(task_id, result="Write fixture files.", cwd=repo)
    cli(repo, "prototype", "skip", task_id, "--by", "Fixture", "--words", "Proceed")
    cli(repo, "plan", "start", task_id)
    plan = "# Load fixture\n\nGate: small\n\n## Phases\n"
    for phase in range(1, phases + 1):
        plan += f"\n### Phase {phase}: Write fixture\nTerritory: src/phase-{phase}.txt\nWaits: none\n"
    (task_dir / "plan.md").write_text(plan + "\n## Done\n\n1. Confirm the files — you check\n")
    (task_dir / "summary.md").write_text("Write fixture files.\n")
    contract = task_dir / "run.toml"
    draft = re.sub(r"^full = .*", "full = []", contract.read_text(), count=1, flags=re.MULTILINE)
    assert "required = []" in draft
    contract.write_text(draft.replace("required = []", f"required = {json.dumps(check_commands)}", 1))
    write_run_contract(task_dir, phase_checks={n: [f"test -f src/phase-{n}.txt"] for n in range(1, phases + 1)})
    cli(repo, "plan", "compile", task_id)
    satisfy_baseline(task_id, cwd=repo)
    revision = cli_json(repo, "plan", "review", task_id)["revision"]
    cli(repo, "plan", "approve", task_id, "--revision", revision, "--by", "Fixture", "--words", "Proceed")
    project = db.get_project_by_checkout(repo)
    return db.get_task(project.id, task_id)[0]


def measure_process(pid):
    stats = subprocess.check_output(["ps", "-p", str(pid), "-o", "time=,rss=,%cpu="], text=True).split()
    elapsed, rss, cpu = stats
    cpu_seconds = 0.0
    for unit in elapsed.replace("-", ":").split(":"):
        cpu_seconds = cpu_seconds * 60 + float(unit)
    if sys.platform == "darwin":
        listing = subprocess.check_output(["ps", "-M", "-p", str(pid)], text=True)
        threads = len(listing.splitlines()) - 1
        listing = subprocess.check_output(["lsof", "-nP", "-a", "-p", str(pid), "-F", "f"], text=True)
        fds = sum(line[1:].isdigit() for line in listing.splitlines() if line.startswith("f"))
    else:
        proc = Path("/proc") / str(pid)
        threads = len(list((proc / "task").iterdir()))
        fds = len(list((proc / "fd").iterdir()))
    return dict(pid=pid, cpu_seconds=cpu_seconds, cpu_percent=float(cpu), rss_kib=int(rss),
                threads=threads, fds=fds)


def combined_load(root, scratch_files, metrics, cleanup):
    state = init_state_env(root)
    os.environ["RUNWELD_FACTORIES_DIR"] = str(root / "factories")
    factory = root / "factory"
    runner = root / "fake-codex"
    runner.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("resource_load_worker.py").read_text())
    runner.chmod(0o755)
    repos = [make_repo(root, name) for name in ("alpha", "beta")]
    tasks = []
    pids = {}
    receipts = {}
    stop_clients = Event()
    timings = []
    origin = time.monotonic()
    sample_label = "before"

    def worker_events():
        path = root / "worker-events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def slots():
        snapshot = slot_snapshot()
        for kind, limit in (("agents", 2), ("checks", 1)):
            occupancy = snapshot[kind]
            assert occupancy["limit"] == limit and occupancy["running"] <= limit, (kind, occupancy)
        return snapshot

    def active_workers(kind):
        events = Counter(event for worker_kind, _, event, _ in worker_events() if worker_kind == kind)
        return events["start"] - events["end"]

    def wait_for(predicate, message):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(0.08)
        raise AssertionError(f"{message}. Slots: {slots()}. Events: {worker_events()}")

    def get(path="/api/state", *, etag=None, disconnect=False):
        started = time.monotonic()
        label = sample_label
        client = HTTPConnection(address.hostname, address.port, timeout=5)
        status = "disconnect" if disconnect else "error"
        try:
            client.request("GET", path, headers={"If-None-Match": etag} if etag else {})
            if disconnect:
                return None
            response = client.getresponse()
            status = response.status
            return status, response.headers, response.read()
        finally:
            client.close()
            timings.append({"label": label, "path": path.split("?")[0], "status": status,
                            "elapsed_ms": round((time.monotonic() - started) * 1000, 3)})

    def observe(label, sockets=0):
        nonlocal sample_label
        sample_label = label
        sample = {"label": label, "elapsed_seconds": round(time.monotonic() - origin, 3), "slots": slots()}
        if metrics is not None:
            with ExitStack() as readers:
                for _ in range(sockets):
                    conn = readers.enter_context(socket.create_connection((address.hostname, address.port), timeout=3))
                    conn.sendall(b"GET /api/state HTTP/1.1\r\nHost: localhost\r\n")
                assert get("/healthz")[0] == 200
                sample.update({name: measure_process(pid) for name, pid in pids.items()})
        report["samples"].append(sample)
        return sample

    def release_tasks():
        (root / "release-checks").touch()
        for task in tasks:
            (task.task_dir / "release-agents").touch()

    def stop_runtime():
        release_tasks()
        for task in tasks:
            if task.pk in receipts:
                cli(task.worktree, "stop", task.task_id, check=False)
        stop_test_runtime(root, state)

    cleanup.callback(stop_runtime)
    cli(root, "factory", "init", "load", str(factory))
    cli(root, "profile", "add", "fixture", "--factory", "load", "--primary", "fixture",
        "--primary-provider", "codex", "--secondary", "fixture", "--secondary-provider", "codex")
    for repo in repos:
        cli(repo, "project", "onboard", "--factory", "load", "--profile", "fixture")

    for number, check_count in enumerate((2, 2, 1, 1, 1)):
        commands = [shlex.join([str(runner), "check", str(root), f"{number}/{index}"])
                    for index in range(check_count)]
        tasks.append(prepare(repos[number % 2], number, 3 if number == 2 else 1, commands))

    artifacts = tasks[2].task_dir / "artifacts"
    scratch = artifacts / "scratch"
    for index in range(scratch_files):
        shard = scratch / str(index // 250)
        shard.mkdir(parents=True, exist_ok=True)
        (shard / f"junk-{index}.txt").touch()
    capture = artifacts / "review" / "capture.txt"
    capture.parent.mkdir()
    capture.write_text("First fixture capture\n")
    (capture.parent / "linked.txt").symlink_to(capture)

    pids["daemon"] = cli_json(root, "daemon", "start")["pid"]
    ui = cli_json(root, "ui", "start", "--port", "0")
    pids["ui"] = ui["pid"]
    address = urlsplit(ui["url"])
    cleanup.callback(cli, root, "ui", "stop", check=False)
    report = {"platform": platform.platform(), "scratch_files": scratch_files, "samples": [],
              "http_ms": timings}
    if metrics is not None:
        metrics.mkdir(parents=True, exist_ok=True)

        def save():
            report["worker_events"] = worker_events()
            (metrics / "load.json").write_text(json.dumps(report, indent=2) + "\n")
            for path in (*state.glob("*.log"), *(t.task_dir / "logs" / "run.log" for t in tasks)):
                if path.is_file():
                    name = f"{path.parent.parent.name}-run.log" if path.name == "run.log" else path.name
                    shutil.copyfile(path, metrics / name)

        cleanup.callback(save)

    before = observe("before")
    status, headers, body = get()
    assert status == 200 and b"junk-0.txt" not in body
    snapshot = json.loads(body)
    assert sorted(len(project["tasks"]) for project in snapshot["projects"]) == [2, 3]
    assert get(etag=headers["ETag"])[0] == 304

    def launch(task, *, queued=False):
        receipt = cli_json(task.worktree, "run", task.task_id, "--runner-bin", f"codex={runner}", "--detach")
        assert receipt["outcome"] in ("started", "queued") and receipt["detached"], receipt
        receipts[task.pk] = receipt["request_id"]
        if queued:
            assert (receipt["outcome"], receipt["state"]) == ("queued", "queued"), receipt

    for task in tasks[:2]:
        (task.task_dir / "release-agents").touch()
        launch(task)
    wait_for(lambda: slots()["checks"]["queued"] == 3 and active_workers("checks") == 1,
             "One check should run with three waiting")
    launch(tasks[2])
    wait_for(lambda: slots()["agents"]["queued"] == 1 and active_workers("agents") == 2,
             "Two of three independent phases should start")
    for task in tasks[3:]:
        launch(task, queued=True)

    def saturated():
        view = slots()
        return view if view["agents"]["running"] == 2 and view["agents"]["queued"] == 3 else None

    queued = wait_for(saturated, "Two agents should run with three waiting")
    assert queued["checks"] == {"running": 1, "queued": 3, "limit": 1}, queued
    expected = {
        kind: sorted((item["position"], pk, item["stage"], item["role"], item["subkey"])
                     for pk, items in queued["tasks"].items() for item in items if item["kind"] == kind)
        for kind in ("agents", "checks")
    }
    active = [attempt for task in tasks for attempt in db.list_attempts(task.pk)
              if attempt["status"] == "running" and db.attempt_process_alive(attempt)]
    assert len(active) == 3, active
    during = observe("during", sockets=6)

    def poll(client_number):
        etag = None
        while not stop_clients.is_set():
            status, headers, body = get(etag=etag)
            assert status in (200, 304, 503), status
            if status == 200:
                assert b"junk-0.txt" not in body
                etag = headers["ETag"]
            if status in (200, 304) and client_number == 0:
                get(disconnect=True)
                assert get("/healthz")[0] == 200
            stop_clients.wait(0.25)

    with ThreadPoolExecutor(max_workers=4) as pool:
        clients = [pool.submit(poll, number) for number in range(4)]
        try:
            assert not cli_json(root, "daemon", "stop")["running"]
            restarted = cli_json(root, "daemon", "start")["pid"]
            assert restarted != pids["daemon"]
            pids["daemon"] = restarted
            recovered = observe("restarted")["slots"]
            assert recovered["active"] == queued["active"], (recovered, queued)
            for kind in expected:
                observed = sorted((item["position"], pk, item["stage"], item["role"], item["subkey"])
                                  for pk, items in recovered["tasks"].items() for item in items if item["kind"] == kind)
                assert observed == expected[kind], (kind, observed, expected[kind])
            assert all(db.attempt_process_alive(attempt) for attempt in active)
            release_tasks()

            task_id = tasks[2].task_id
            catalog_status, _, catalog_body = get("/api/task/evidence?" + urlencode({"task": task_id}))
            assert catalog_status == 200 and b"junk-0.txt" not in catalog_body and b"linked.txt" not in catalog_body
            query = urlencode({"task": task_id, "id": "review:artifacts/review/capture.txt"})
            first = get("/api/evidence?" + query)
            assert first[0] == 200 and json.loads(first[2])["text"] == "First fixture capture\n"
            capture.write_text("Updated fixture capture\n")
            changed = get("/api/evidence?" + query)
            assert changed[0] == 200 and json.loads(changed[2])["text"] == "Updated fixture capture\n"
            query = urlencode({"task": task_id, "id": "review:artifacts/review/linked.txt"})
            assert get("/api/evidence?" + query)[0] == 404

            for task in tasks:
                receipt = cli_json(task.worktree, "task", "status", task.task_id, "--wait", receipts[task.pk])
                assert (receipt["outcome"], receipt["stage"]) == ("waiting_human", "judge"), receipt
        finally:
            stop_clients.set()
        for client in clients:
            client.result()

    drained = wait_for(lambda: not (view := slots())["active"] and not view["tasks"] and view,
                       "Human waits should leave both queues empty")
    assert drained["agents"]["running"] == drained["checks"]["running"] == 0
    attempts = {(task.pk, a["stage"], a["role"], a["subkey"]): a["id"]
                for task in tasks for a in db.list_attempts(task.pk)}
    for kind, entries in expected.items():
        order = [attempts[tuple(key)] for _, *key in entries]
        assert order == sorted(order), (kind, entries, order)

    starts = Counter((kind, name) for kind, name, event, _ in worker_events() if event == "start")
    assert all(count == 1 for count in starts.values()), starts
    assert sum(kind == "checks" for kind, _ in starts) == 7, starts
    active_counts = Counter()
    peak = Counter()
    for kind, _, event, _ in sorted(worker_events(), key=lambda record: record[3]):
        active_counts[kind] += 1 if event == "start" else -1
        peak[kind] = max(peak[kind], active_counts[kind])
    assert peak == {"agents": 2, "checks": 1} and not any(active_counts.values()), (peak, active_counts)
    assert any(entry["status"] == "disconnect" for entry in timings)
    assert all(task.worktree.is_dir() for task in tasks)
    after = observe("after")
    assert get()[0] == 200 and get("/healthz")[0] == 200
    if metrics is not None:
        assert during["ui"]["threads"] <= before["ui"]["threads"] + 12, during
        assert during["ui"]["fds"] <= before["ui"]["fds"] + 16, during
        for name in pids:
            assert after[name]["threads"] <= before[name]["threads"] + 2, (name, before, during, after)
            assert after[name]["fds"] <= before[name]["fds"] + 4, (name, before, during, after)


if __name__ == "__main__":
    logs = os.environ.get("RUNWELD_RESOURCE_LOAD_LOGS")
    with tempfile.TemporaryDirectory(prefix="runweld-load-") as temp, ExitStack() as cleanup:
        combined_load(Path(temp), 23_000 if logs else 120, Path(logs).resolve() if logs else None, cleanup)
