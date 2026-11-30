#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import hashlib
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

sys.path.insert(0, str(Path("test/cli").resolve()))
from v8_helpers import BIN_RUNWELD, clean_env, git_run, make_repo, onboard_repo, run_cli


def http_get(url: str, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def http_post(url: str):
    req = urllib.request.Request(url, data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


with tempfile.TemporaryDirectory() as td:
    repo = make_repo(Path(td))
    onboard_repo(repo)

    proc = subprocess.Popen(
        [str(BIN_RUNWELD), "ui", "--no-open"],
        cwd=str(repo),
        env=clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        m = re.search(r"(http://127\.0\.0\.1:\d+)", line)
        assert m, f"expected loopback URL on stdout, got: {line!r}"
        base_url = m.group(1)

        # 1. HTML SPA + healthz + read-only 405 enforcement
        st, _h, html = http_get(f"{base_url}/")
        assert st == 200
        html_text = html.decode("utf-8")
        assert "oklch(15% 0 0)" in html_text
        assert "Нужно решение" in html_text and "В работе" in html_text and "Завершены" in html_text
        assert "vue.global.prod.js" in html_text and "cdn.tailwindcss.com" in html_text

        st, _h, hz = http_get(f"{base_url}/healthz")
        assert st == 200 and json.loads(hz)["ok"] is True
        assert http_post(f"{base_url}/api/state") == 405
        # DNS rebinding guard: non-loopback Host header rejected with 403
        st403, _h, _b = http_get(f"{base_url}/api/state", {"Host": "evil.example.com"})
        assert st403 == 403

        # Out-of-range --port returns clean RunweldError (no traceback)
        bad_port = run_cli(["ui", "--port", "70000", "--no-open"], cwd=repo)
        assert bad_port.returncode == 1 and "bad-port" in bad_port.stderr

        # 2. Empty project state + RFC 9110 ETag 304 caching (quoted, weak W/, comma list, *)
        st, hdrs, body = http_get(f"{base_url}/api/state")
        assert st == 200
        etag1 = hdrs.get("ETag")
        assert etag1
        data1 = json.loads(body)
        assert data1["tasks"] == []
        for inm in (etag1, f"W/{etag1}", f'"other", {etag1}', "*"):
            st304, _h, _b = http_get(f"{base_url}/api/state", {"If-None-Match": inm})
            assert st304 == 304, f"expected 304 for If-None-Match={inm!r}, got {st304}"

        # 3. Create 2 parallel tasks: one waiting on human (`spec`), one cruising in `build`
        a = json.loads(
            run_cli(
                ["task", "start", "feat-spec", "--goal", "Waiting on spec approval", "--grill-route", "skip", "--prototype-route", "skip", "--json"],
                cwd=repo,
                check=True,
            ).stdout
        )
        tdir_a = Path(a["task_dir"])
        run_cli(["spec", "start", "feat-spec"], cwd=repo, check=True)
        (tdir_a / "spec.md").write_text("# Spec\n\n## Why\nBecause.\n\n## Spec\nnone\n", encoding="utf-8")
        run_cli(["spec", "check", "feat-spec"], cwd=repo, check=True)

        b = json.loads(
            run_cli(
                ["task", "start", "feat-build", "--goal", "Cruising in build", "--grill-route", "skip", "--prototype-route", "skip", "--json"],
                cwd=repo,
                check=True,
            ).stdout
        )
        tdir_b = Path(b["task_dir"])
        run_cli(["spec", "approve", "feat-build", "--none", "--reason", "Internal", "--by", "Oleg", "--words", "ok"], cwd=repo, check=True)
        run_cli(["plan", "start", "feat-build"], cwd=repo, check=True)
        (tdir_b / "plan.md").write_text("# Build\n\nGate: small\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Done — you check\n", encoding="utf-8")
        run_cli(["plan", "compile", "feat-build"], cwd=repo, check=True)
        (tdir_b / "summary.md").write_text("One phase.\n", encoding="utf-8")
        rev = json.loads(run_cli(["plan", "review", "feat-build", "--json"], cwd=repo, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "feat-build", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=repo, check=True)

        # Old ETag now yields fresh 200 with both tasks accurately classified
        st2, hdrs2, body2 = http_get(f"{base_url}/api/state", {"If-None-Match": etag1})
        assert st2 == 200
        etag2 = hdrs2.get("ETag")
        assert etag2 and etag2 != etag1
        data2 = json.loads(body2)
        by_id = {t["id"]: t for t in data2["tasks"]}
        assert set(by_id) == {"feat-spec", "feat-build"}
        assert by_id["feat-spec"]["needs_human"] is True
        assert by_id["feat-spec"]["artifacts"]["run_toml"] is not None
        assert by_id["feat-spec"]["artifacts"]["spec_md"] is not None
        assert by_id["feat-build"]["needs_human"] is False
        assert by_id["feat-build"]["stage"] == "build"
        assert len(by_id["feat-build"]["plan"]["phases"]) == 1

        # Repeating with new ETag returns 304 and zero repo/task mutations
        def _hash_tasks_dir(root: Path) -> str:
            h = hashlib.sha256()
            troot = root / ".runweld" / "tasks"
            for p in sorted(troot.rglob("*")):
                if p.is_file():
                    h.update(str(p.relative_to(troot)).encode())
                    h.update(p.read_bytes())
            return h.hexdigest()

        before_hash = _hash_tasks_dir(repo)
        st3, _h, _b = http_get(f"{base_url}/api/state", {"If-None-Match": etag2})
        assert st3 == 304
        assert _hash_tasks_dir(repo) == before_hash
        assert git_run(["status", "--porcelain"], cwd=repo) == ""
    finally:
        proc.send_signal(signal.SIGINT)
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0 on SIGINT, got {rc}"

print("ok")
PY
