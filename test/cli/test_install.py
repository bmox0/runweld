"""End-to-end installation, installed CLI/UI assets, `runweld update`, and Python 3.11+ discovery tests."""

from __future__ import annotations

import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from cli_helpers import REPO_ROOT, clean_env, init_state_env, make_repo, onboard_repo, run_cli


class TestRunweldInstall(unittest.TestCase):
    def test_install_ui_update_and_python_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            prefix = tmp / "prefix"
            inst_proc = subprocess.run(
                [str(REPO_ROOT / "scripts" / "install-runweld"), "--prefix", str(prefix)],
                env=clean_env(state_dir=sdir),
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert "herdr-core (hc): OK" in inst_proc.stdout, inst_proc.stdout
            installed = prefix / "bin" / "runweld"
            assert installed.is_file()

            # Verify installer also reports MISSING when `hc` is not installed
            miss_proc = subprocess.run(
                [str(REPO_ROOT / "scripts" / "install-runweld"), "--prefix", str(prefix)],
                env=clean_env({"RUNWELD_HC_BIN": str(tmp / "missing-hc")}, state_dir=sdir),
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert (
                "herdr-core (hc): MISSING" in miss_proc.stdout and "https://herdr.dev/core/" in miss_proc.stdout
            ), miss_proc.stdout

            probe = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from runweld.guides.loader import package_repo_root; "
                "print(package_repo_root() / 'install.sh')"
            )
            src_installer = Path(
                subprocess.run(
                    [sys.executable, "-B", "-c", probe, str(REPO_ROOT / "src")],
                    env=clean_env(state_dir=sdir),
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
                    env=clean_env(state_dir=sdir),
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ).stdout.strip()
            )
            assert inst_installer.is_file() and inst_installer.resolve() == (rel_root / "install.sh").resolve()

            # Run outside repo: --version, help, help guide, help role, global next
            version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
            ver = run_cli(["--version"], cwd=tmp, binary=installed, state_dir=sdir, check=True)
            assert ver.stdout.strip() == f"runweld {version}", ver.stdout
            h = run_cli(["help"], cwd=tmp, binary=installed, state_dir=sdir, check=True)
            assert "Base commands (18)" in h.stdout and "Workflow stages (8" in h.stdout
            assert "skills" in h.stdout and "\n  session " not in h.stdout
            # [distribution#execution-host] Installed help directs operators to the required host.
            assert "requires running local herdr-core (hc)" in h.stdout, h.stdout
            install_help = run_cli(["help", "guide", "install"], cwd=tmp, binary=installed, state_dir=sdir, check=True)
            assert "https://herdr.dev/core/" in install_help.stdout, install_help.stdout
            assert "hc server start" in install_help.stdout, install_help.stdout
            assert (rel_root / "resources" / "prompts" / "implementer-phase.md").is_file()
            assert (rel_root / "resources" / "prompts" / "lander.md").is_file()
            assert (rel_root / "resources" / "skills" / "runweld" / "SKILL.md").is_file()
            assert (rel_root / "src" / "runweld" / "ui" / "dashboard.html").is_file()
            assert (rel_root / "src" / "runweld" / "ui" / "vendor" / "vue.global.prod.js").is_file()
            inst_home = tmp / "inst-home"
            inst_home.mkdir()
            sk_st = json.loads(
                run_cli(
                    ["skills", "status", "--home", str(inst_home), "--json"],
                    cwd=tmp,
                    binary=installed,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert sk_st, sk_st
            g = run_cli(["help", "guide", "tdd"], cwd=tmp, binary=installed, state_dir=sdir, check=True)
            assert len(g.stdout) > 100
            r = run_cli(["help", "role", "implementer"], cwd=tmp, binary=installed, state_dir=sdir, check=True)
            assert len(r.stdout) > 100
            out_next = json.loads(
                run_cli(["next", "--json"], cwd=tmp, binary=installed, state_dir=sdir, check=True).stdout
            )
            assert out_next["scope"] == "global"

            # Browser helper passthrough via installed release assets
            br = run_cli(["review", "verify", "browser", "help"], cwd=tmp, binary=installed, state_dir=sdir, check=True)
            assert "goto" in br.stdout or "up" in br.stdout

            # [ui#english-interface] The installed global dashboard reads real tasks without translating their evidence.
            repo = make_repo(tmp)
            onboard_repo(repo, binary=installed, state_dir=sdir)
            empty = subprocess.Popen(
                [str(installed), "ui", "serve", "--port", "0"],
                cwd=tmp,
                env=clean_env(state_dir=sdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert empty.stdout is not None
                url = empty.stdout.readline().strip().split()[-1]
                assert urlsplit(url).hostname == "127.0.0.1"
                with urlopen(url + "/api/state", timeout=5) as response:
                    snap = json.load(response)
                    assert [t for p in snap["projects"] for t in p["tasks"]] == []
            finally:
                empty.send_signal(signal.SIGINT)
                assert empty.wait(timeout=5) == 0

            goal = "Créer un rapport"
            started = json.loads(
                run_cli(
                    ["task", "start", "hello-v9", "--goal", goal, "--json"],
                    cwd=repo,
                    binary=installed,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            assert started["stage"] == "clarify"
            nxt = run_cli(["next", "hello-v9", "--details"], cwd=repo, binary=installed, state_dir=sdir, check=True)
            assert "Current stage instructions" in nxt.stdout
            assert "# Clarify" in nxt.stdout
            spec = "# Recorded specification\r\n\r\nИсходный текст.\r\n"
            task_dir = Path(started["task_dir"])
            (task_dir / "spec.md").write_bytes(spec.encode())
            preview = b"<!doctype html><button>Fixture preview</button>"
            (task_dir / "artifacts" / "preview.html").write_bytes(preview)

            # Start installed daemon and deep-link via `ui open`
            opened = json.loads(
                run_cli(
                    ["ui", "open", "hello-v9", "--port", "0", "--no-open", "--json"],
                    cwd=repo,
                    binary=installed,
                    state_dir=sdir,
                    check=True,
                ).stdout
            )
            try:
                url = opened["target_url"]
                parts = urlsplit(url)
                assert parse_qs(parts.query) == {"project": ["work/project"], "task": ["hello-v9"]}
                base = f"{parts.scheme}://{parts.netloc}"
                with urlopen(url, timeout=5) as response:
                    html = response.read()
                html_text = html.decode("utf-8")
                assert 'lang="en"' in html_text and "Waiting on you" in html_text
                assert "runweld-csrf" not in html_text
                assert "/api/events" not in html_text
                assert "EventSource" not in html_text
                assert not re.search(r"[\u0400-\u04ff]", html_text)
                assert html == (rel_root / "src/runweld/ui/dashboard.html").read_bytes()
                with urlopen(base + "/vendor/vue.global.prod.js", timeout=5) as response:
                    assert response.read() == (rel_root / "src/runweld/ui/vendor/vue.global.prod.js").read_bytes()
                with urlopen(base + "/api/state", timeout=5) as response:
                    snap = json.load(response)
                    task, = [t for p in snap["projects"] for t in p["tasks"]]
                assert (task["id"], task["goal"], task["stage"]) == ("hello-v9", goal, "clarify")
                assert "evidence" not in task
                params = urlencode({"project": "work/project", "task": task["id"]})
                with urlopen(base + "/api/task/evidence?" + params, timeout=5) as response:
                    evidence = json.load(response)["evidence"]
                spec_item = next(item for item in evidence["plan"] if item["name"] == "spec.md")
                params = urlencode({"project": "work/project", "task": task["id"], "id": spec_item["id"]})
                with urlopen(base + "/api/evidence?" + params, timeout=5) as response:
                    assert json.load(response)["text"] == spec
                preview_item, = evidence["prototype"]
                params = urlencode(
                    {"project": "work/project", "task": task["id"], "id": preview_item["id"], "view": "preview"}
                )
                with urlopen(base + "/api/evidence?" + params, timeout=5) as response:
                    assert response.read() == preview
                    assert "sandbox allow-scripts" in response.headers["Content-Security-Policy"]
                    assert "allow-same-origin" not in response.headers["Content-Security-Policy"]
            finally:
                run_cli(["ui", "stop"], cwd=tmp, binary=installed, state_dir=sdir, check=True)

            # End-to-end `runweld update` refreshes already-installed managed skills & restarts running execution daemon
            upd_home = tmp / "upd-home"
            upd_home.mkdir()
            upd_env = {"HOME": str(upd_home), "CODEX_HOME": ""}
            # Install managed skills only for agents + agy
            run_cli(
                ["skills", "install", "--target", "agents", "--target", "agy", "--json"],
                cwd=tmp,
                binary=installed,
                state_dir=sdir,
                env=upd_env,
                check=True,
            )
            # Downgrade managed targets to verify update refreshes them
            bundled_skill = (REPO_ROOT / "resources" / "skills" / "runweld" / "SKILL.md").read_text(encoding="utf-8")
            for managed_dir in (upd_home / ".agents/skills/runweld", upd_home / ".gemini/config/skills/runweld"):
                (managed_dir / "SKILL.md").write_text("# stale skill\n", encoding="utf-8")
                (managed_dir / ".runweld-skill.json").write_text(
                    json.dumps({"skill": "runweld", "version": "0.0.1"}), encoding="utf-8"
                )
            # Unmanaged custom skill in claude (no .runweld-skill.json) + empty .codex dir
            custom_claude = upd_home / ".claude/skills/runweld"
            custom_claude.mkdir(parents=True, exist_ok=True)
            (custom_claude / "SKILL.md").write_text("# custom unmanaged skill\n", encoding="utf-8")
            (upd_home / ".codex").mkdir(parents=True, exist_ok=True)

            def patch_local_installer():
                cur_id = (prefix / "lib" / "runweld" / "current").read_text(encoding="utf-8").strip()
                cur_installer = prefix / "lib" / "runweld" / "releases" / cur_id / "install.sh"
                cur_installer.write_text(
                    f"#!/usr/bin/env bash\nset -euo pipefail\nexec {str(REPO_ROOT / 'scripts' / 'install-runweld')!r} \"$@\"\n",
                    encoding="utf-8",
                )
                cur_installer.chmod(0o755)

            try:
                # Start execution daemon before update
                d_before = json.loads(
                    run_cli(
                        ["daemon", "start", "--json"],
                        cwd=tmp,
                        binary=installed,
                        state_dir=sdir,
                        env=upd_env,
                        check=True,
                    ).stdout
                )
                assert d_before["running"] is True and isinstance(d_before["pid"], int), d_before
                old_daemon_pid = d_before["pid"]

                patch_local_installer()
                run_cli(
                    ["update", "--prefix", str(prefix)],
                    cwd=tmp,
                    binary=installed,
                    state_dir=sdir,
                    env=upd_env,
                    check=True,
                )

                # Managed targets refreshed to current bundled SKILL.md and VERSION
                for managed_dir in (upd_home / ".agents/skills/runweld", upd_home / ".gemini/config/skills/runweld"):
                    assert (managed_dir / "SKILL.md").read_text(encoding="utf-8") == bundled_skill
                    marker = json.loads((managed_dir / ".runweld-skill.json").read_text(encoding="utf-8"))
                    assert marker["version"] == version, marker
                # Unmanaged and uninstalled targets left untouched
                assert (custom_claude / "SKILL.md").read_text(encoding="utf-8") == "# custom unmanaged skill\n"
                assert not (custom_claude / ".runweld-skill.json").exists()
                assert not (upd_home / ".codex/skills/runweld/SKILL.md").exists()
                assert not (upd_home / ".config/opencode/skills/runweld/SKILL.md").exists()
                # Execution daemon restarted with a new PID
                d_after = json.loads(
                    run_cli(
                        ["daemon", "status", "--json"],
                        cwd=tmp,
                        binary=installed,
                        state_dir=sdir,
                        env=upd_env,
                        check=True,
                    ).stdout
                )
                assert d_after["running"] is True and d_after["pid"] != old_daemon_pid, (old_daemon_pid, d_after)

                # `--no-restart` keeps the execution daemon PID unchanged
                patch_local_installer()
                run_cli(
                    ["update", "--prefix", str(prefix), "--no-restart"],
                    cwd=tmp,
                    binary=installed,
                    state_dir=sdir,
                    env=upd_env,
                    check=True,
                )
                d_same = json.loads(
                    run_cli(
                        ["daemon", "status", "--json"],
                        cwd=tmp,
                        binary=installed,
                        state_dir=sdir,
                        env=upd_env,
                        check=True,
                    ).stdout
                )
                assert d_same["running"] is True and d_same["pid"] == d_after["pid"], (d_after, d_same)

                # Stopped execution daemon stays stopped across update
                run_cli(
                    ["daemon", "stop", "--json"],
                    cwd=tmp,
                    binary=installed,
                    state_dir=sdir,
                    env=upd_env,
                    check=True,
                )
                patch_local_installer()
                run_cli(
                    ["update", "--prefix", str(prefix)],
                    cwd=tmp,
                    binary=installed,
                    state_dir=sdir,
                    env=upd_env,
                    check=True,
                )
                d_stopped = json.loads(
                    run_cli(
                        ["daemon", "status", "--json"],
                        cwd=tmp,
                        binary=installed,
                        state_dir=sdir,
                        env=upd_env,
                        check=True,
                    ).stdout
                )
                assert d_stopped["running"] is False, d_stopped
            finally:
                run_cli(["daemon", "stop"], cwd=tmp, binary=installed, state_dir=sdir, env=upd_env, check=False)

            # Python 3.11+ auto-discovery works when `python3` on PATH is < 3.11 while versioned `python3.14` exists
            py_shim = tmp / "py-shim"
            py_shim.mkdir()
            fake_old_py3 = py_shim / "python3"
            fake_old_py3.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            fake_old_py3.chmod(0o755)
            (py_shim / "python3.14").symlink_to(sys.executable)
            shim_env = clean_env({"PATH": f"{py_shim}:/usr/bin:/bin"}, state_dir=sdir)
            shim_env.pop("RUNWELD_PYTHON", None)
            # 1) install.sh `_find_python311` selects `python3.14` even when `python3` fails the >=3.11 check
            found_py = subprocess.run(
                ["bash", "-c", 'eval "$(sed \'$d\' "$1")"; _find_python311', "_", str(REPO_ROOT / "install.sh")],
                env=shim_env,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout.strip()
            assert Path(found_py).resolve() == Path(sys.executable).resolve(), found_py
            # 2) install.sh rejects an invalid RUNWELD_PYTHON cleanly
            bad_py = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh")],
                env=clean_env({"RUNWELD_PYTHON": str(fake_old_py3)}, state_dir=sdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert bad_py.returncode != 0 and "RUNWELD_PYTHON=" in bad_py.stderr, bad_py.stderr
            # 3) On hosts where /usr/bin/python3 is < 3.11 (e.g. macOS 3.9), launcher and installer re-exec transparently
            sys_py3 = Path("/usr/bin/python3")
            if sys_py3.is_file():
                probe_old = subprocess.run(
                    [str(sys_py3), "-c", "import sys; sys.exit(0 if sys.version_info < (3, 11) else 1)"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if probe_old.returncode == 0:
                    reexec_ver = subprocess.run(
                        [str(sys_py3), str(installed), "--version"],
                        env=shim_env,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    assert reexec_ver.stdout.strip() == f"runweld {version}", reexec_ver.stdout
                    reexec_prefix = tmp / "reexec-prefix"
                    subprocess.run(
                        [str(sys_py3), str(REPO_ROOT / "scripts" / "install-runweld"), "--prefix", str(reexec_prefix)],
                        env=shim_env,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    assert (reexec_prefix / "bin" / "runweld").is_file()
                    bad_launcher = subprocess.run(
                        [str(sys_py3), str(installed), "--version"],
                        env=clean_env({"RUNWELD_PYTHON": str(fake_old_py3)}, state_dir=sdir),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    assert (
                        bad_launcher.returncode != 0 and "RUNWELD_PYTHON=" in bad_launcher.stderr
                    ), bad_launcher.stderr


if __name__ == "__main__":
    unittest.main()
