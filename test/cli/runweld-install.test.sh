#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

sys.path.insert(0, str(Path("test/cli").resolve()))
from v8_helpers import REPO_ROOT, clean_env, make_repo, onboard_repo, run_cli

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    prefix = tmp / "prefix"
    subprocess.run(
        [str(REPO_ROOT / "scripts" / "install-runweld"), "--prefix", str(prefix)],
        env=clean_env(),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    installed = prefix / "bin" / "runweld"
    assert installed.is_file()

    # Verify package_repo_root() / "install.sh" resolves to an existing install.sh
    # both in the source checkout AND inside the installed release under --prefix
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from runweld.guides.loader import package_repo_root; "
        "print(package_repo_root() / 'install.sh')"
    )
    src_installer = Path(
        subprocess.run(
            [sys.executable, "-B", "-c", probe, str(REPO_ROOT / "src")],
            env=clean_env(),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()
    )
    assert src_installer.is_file() and src_installer.resolve() == (REPO_ROOT / "install.sh").resolve()

    rel_id = (prefix / "lib" / "runweld" / "current").read_text(encoding="utf-8").strip()
    rel_root = (prefix / "lib" / "runweld" / "releases" / rel_id).resolve()
    inst_installer = Path(
        subprocess.run(
            [sys.executable, "-B", "-c", probe, str(rel_root / "src")],
            env=clean_env(),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.strip()
    )
    assert inst_installer.is_file() and inst_installer.resolve() == (rel_root / "install.sh").resolve()

    # Run outside repo: --version, help, help guide, help role, next
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    ver = run_cli(["--version"], cwd=tmp, binary=installed, check=True)
    assert ver.stdout.strip() == f"runweld {version}", ver.stdout
    h = run_cli(["help"], cwd=tmp, binary=installed, check=True)
    assert "Base commands (6):" in h.stdout and "Workflow stages (9" in h.stdout
    g = run_cli(["help", "guide", "tdd"], cwd=tmp, binary=installed, check=True)
    assert len(g.stdout) > 100
    r = run_cli(["help", "role", "implementer"], cwd=tmp, binary=installed, check=True)
    assert len(r.stdout) > 100
    out_next = json.loads(run_cli(["next", "--json"], cwd=tmp, binary=installed, check=True).stdout)
    assert out_next["scope"] == "none"

    # Browser helper passthrough via installed release assets
    br = run_cli(["review", "verify", "browser", "help"], cwd=tmp, binary=installed, check=True)
    assert "goto" in br.stdout or "up" in br.stdout

    # [ui#english-interface] The installed dashboard reads real tasks without translating their evidence.
    repo = make_repo(tmp)
    onboard_repo(repo, binary=installed)
    empty = subprocess.Popen(
        [str(installed), "ui", "--no-open"], cwd=repo, env=clean_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        url = empty.stdout.readline().strip().split()[-1]
        assert urlsplit(url).hostname == "127.0.0.1"
        with urlopen(url + "/api/state", timeout=5) as response:
            assert json.load(response)["tasks"] == []
    finally:
        empty.send_signal(signal.SIGINT)
        assert empty.wait(timeout=5) == 0

    goal = "Créer un rapport"
    started = json.loads(
        run_cli(["task", "start", "hello-v8", "--goal", goal, "--json"], cwd=repo, binary=installed, check=True).stdout
    )
    assert started["stage"] == "grill"
    nxt = run_cli(["next", "hello-v8", "--details"], cwd=repo, binary=installed, check=True)
    assert "Current stage instructions" in nxt.stdout
    assert "# Grill" in nxt.stdout
    spec = "# Recorded specification\r\n\r\nИсходный текст.\r\n"
    task_dir = Path(started["task_dir"])
    (task_dir / "spec.md").write_bytes(spec.encode())
    preview = b"<!doctype html><button>Fixture preview</button>"
    (task_dir / "artifacts" / "preview.html").write_bytes(preview)

    populated = subprocess.Popen(
        [str(installed), "ui", "hello-v8", "--no-open"], cwd=repo, env=clean_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        url = populated.stdout.readline().strip().split()[-1]
        parts = urlsplit(url)
        assert parse_qs(parts.query) == {"task": ["hello-v8"]}
        base = f"{parts.scheme}://{parts.netloc}"
        with urlopen(url, timeout=5) as response:
            html = response.read()
        assert html == (rel_root / "src/runweld/ui/dashboard.html").read_bytes()
        assert b'lang="en"' in html and b"Waiting on you" in html
        assert not re.search(r"[\u0400-\u04ff]", html.decode())
        with urlopen(base + "/api/state", timeout=5) as response:
            task, = json.load(response)["tasks"]
        assert (task["id"], task["goal"], task["stage"]) == ("hello-v8", goal, "grill")
        spec_item = next(item for item in task["evidence"]["spec"] if item["name"] == "spec.md")
        params = urlencode({"task": task["id"], "id": spec_item["id"]})
        with urlopen(base + "/api/evidence?" + params, timeout=5) as response:
            assert json.load(response)["text"] == spec
        preview_item, = task["evidence"]["prototype"]
        params = urlencode({"task": task["id"], "id": preview_item["id"], "view": "preview"})
        with urlopen(base + "/api/evidence?" + params, timeout=5) as response:
            assert response.read() == preview
            assert "sandbox allow-scripts" in response.headers["Content-Security-Policy"]
            assert "allow-same-origin" not in response.headers["Content-Security-Policy"]
    finally:
        populated.send_signal(signal.SIGINT)
        assert populated.wait(timeout=5) == 0

print("ok")
PY
