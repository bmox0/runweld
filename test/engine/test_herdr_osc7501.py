"""CLI/engine tests for Herdr OSC 7501 rendering, terminal hierarchy, timeline, and redaction."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import fake_hc
from cli_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli

from runweld.core.machine import (
    active_round_number,
    attempt_round_number,
    cycle_round_number,
    display_stage_for_state,
    display_stage_label,
    display_stages_for_state,
)
from runweld.core.models import FactoryRef, ProjectRef, TaskRef
from runweld.engine import task_terminal, worker
from runweld.engine.herdr import HERDR_SPACE, hc_get_terminal, herdr_terminal_name
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.task_terminal import (
    append_task_timeline,
    close_task_terminal,
    ensure_task_terminal,
    task_terminal_meta_path,
    task_terminal_name,
    task_timeline_path,
)
from runweld.engine.terminal_ui import (
    WorkerStreamRenderer,
    encode_osc0_title,
    encode_osc7501,
    format_worker_slug,
    format_worker_title,
    provider_app_name,
    shorten_paths,
)
from runweld.factory.config import write_local_secrets
from runweld.runners import RunRequest
from runweld.runners.agy import _describe_tool
from runweld.runners.opencode import OpencodeRunner, _describe_opencode_tool
from runweld.state import db


def _parse_osc7501_all(raw: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for m in re.finditer(r"\x1b\]7501;([^\x07\x1b]*)\x1b\\", raw):
        payload = m.group(1)
        assert ";" not in payload, f"OSC 7501 MUST NOT use ';' separator: {payload!r}"
        pairs = dict(item.split("=", 1) for item in payload.split(":"))
        decoded = dict(pairs)
        for key in ("title", "msg"):
            if key in pairs:
                decoded[key] = base64.b64decode(pairs[key].encode("ascii"), validate=True).decode("utf-8")
        out.append(decoded)
    return out


class TerminalUiTests(unittest.TestCase):
    def test_encode_osc7501_wire_format_and_sanitization(self):
        seq = encode_osc7501(
            "working",
            app="codex",
            title="gpt-5.4 (high) · Phase 3",
            msg="shell: scripts/test",
            progress=42,
            record_id="rec:1\x1b[31m",
        )
        self.assertTrue(seq.startswith("\x1b]7501;"))
        self.assertTrue(seq.endswith("\x1b\\"))
        payload = seq[len("\x1b]7501;") : -len("\x1b\\")]
        self.assertNotIn(";", payload)
        parts = dict(item.split("=", 1) for item in payload.split(":"))
        self.assertEqual(parts["id"], "rec1")
        self.assertEqual(parts["state"], "working")
        self.assertEqual(parts["app"], "codex")
        self.assertEqual(parts["progress"], "42")
        self.assertNotIn("kind", parts)
        self.assertEqual(
            base64.b64decode(parts["title"].encode("ascii"), validate=True).decode("utf-8"),
            "gpt-5.4 (high) · Phase 3",
        )
        self.assertEqual(
            base64.b64decode(parts["msg"].encode("ascii"), validate=True).decode("utf-8"),
            "shell: scripts/test",
        )

        # kind is emitted ONLY when state == "blocked"
        non_blocked = _parse_osc7501_all(encode_osc7501("working", kind="question", app="runweld"))[0]
        self.assertNotIn("kind", non_blocked)
        blocked = _parse_osc7501_all(encode_osc7501("blocked", kind="question", app="runweld", msg="Need input"))[0]
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["kind"], "question")
        self.assertEqual(blocked["msg"], "Need input")

        # Progress clamping + control char / newline sanitization + length caps
        clamped_hi = _parse_osc7501_all(encode_osc7501("working", progress=150))[0]
        clamped_lo = _parse_osc7501_all(encode_osc7501("working", progress=-5))[0]
        self.assertEqual(clamped_hi["progress"], "100")
        self.assertEqual(clamped_lo["progress"], "0")

        dirty = _parse_osc7501_all(
            encode_osc7501(
                "working",
                app="codex:bad\x1b\x07\n",
                title="line1\nline2\x07\x1b[32m" + "x" * 120,
                msg="msg1\r\nmsg2\x00\x1b[0m" + "y" * 200,
            )
        )[0]
        self.assertEqual(dirty["app"], "codexbad")
        self.assertNotIn("\n", dirty["title"])
        self.assertNotIn("\x07", dirty["title"])
        self.assertLessEqual(len(dirty["title"]), 80)
        self.assertNotIn("\n", dirty["msg"])
        self.assertNotIn("\x00", dirty["msg"])
        self.assertLessEqual(len(dirty["msg"]), 140)

        with self.assertRaises(ValueError):
            encode_osc7501("bogus-state")

        osc0 = encode_osc0_title("my\x07tab\n\x1b[31mtitle")
        self.assertEqual(osc0, "\x1b]0;my tab title\x07")

    def test_provider_app_and_worker_title_formatting(self):
        self.assertEqual(provider_app_name("agy"), "antigravity")
        self.assertEqual(provider_app_name("antigravity"), "antigravity")
        self.assertEqual(provider_app_name("codex"), "codex")
        self.assertEqual(provider_app_name("openai"), "codex")
        self.assertEqual(provider_app_name("opencode"), "opencode")
        self.assertEqual(provider_app_name("claude"), "claude")
        self.assertEqual(provider_app_name("shell"), "runweld")
        self.assertEqual(provider_app_name("Custom:Provider"), "customprovider")

        self.assertEqual(format_worker_title("implementer", "phase-3", "gpt-5.4", "high"), "gpt-5.4 (high) · Phase 3")
        self.assertEqual(
            format_worker_title("implementer", "phase-2-repair-1", "gpt-5.4", "high"),
            "gpt-5.4 (high) · Phase 2 (repair 1)",
        )
        self.assertEqual(format_worker_title("implementer", "round-2", "gpt-5.4", ""), "gpt-5.4 · Round 2")
        self.assertEqual(format_worker_title("implementer", "fix-c1-2", "gpt-5.4", "medium"), "gpt-5.4 (medium) · Fix 1.2")
        self.assertEqual(
            format_worker_title("reviewer", "review-cycle-1-initial", "gemini-4-neon", "high"),
            "gemini-4-neon (high) · Reviewer · C1",
        )
        self.assertEqual(
            format_worker_title("verifier", "verify-cycle-2", "gpt-5.4", "medium"),
            "gpt-5.4 (medium) · Verifier · C2",
        )
        self.assertEqual(
            format_worker_title("verifier", "verify-c3", "gpt-5.4", ""),
            "gpt-5.4 · Verifier · C3",
        )
        self.assertEqual(
            format_worker_title("judge", "judge-cycle-1", "gemini-4-neon", "high"),
            "gemini-4-neon (high) · Judge · C1",
        )
        self.assertEqual(
            format_worker_title("judge", "judge-c2-v2", "gemini-4-neon", "high"),
            "gemini-4-neon (high) · Judge · C2",
        )
        self.assertEqual(format_worker_title("lander", "land-cycle-1", "gpt-5.4", ""), "gpt-5.4 · Lander · C1")
        self.assertEqual(format_worker_title("scout", "scout-auth-flow", "gpt-5.4", ""), "gpt-5.4 · Scout · auth flow")
        self.assertEqual(format_worker_title("planner", "draft-plan", "astra-6.3", "high"), "astra-6.3 (high) · Planner")
        self.assertEqual(format_worker_title("prototyper", "prototyper", "astra-6.3", ""), "astra-6.3 · Prototyper")
        self.assertEqual(format_worker_title("reporter", "final-report-abc123", "gpt-5.4", ""), "gpt-5.4 · Reporter")

    def test_worker_stream_renderer_all_events_and_deltas(self):
        buf = io.StringIO()
        renderer = WorkerStreamRenderer(
            title="gpt-5.4 (high) · Phase 1",
            app="codex",
            role="implementer",
            subkey="phase-1",
            provider="codex",
            model="gpt-5.4",
            effort="high",
            task_uid="work:demo/t1",
            cwd="/tmp/repo",
            stream=buf,
            osc_enabled=True,
        )
        renderer.start()
        renderer.provider_started()
        renderer.handle_event({"kind": "session", "text": "sess-123"})
        renderer.handle_event({"kind": "thinking", "text": "Checking ", "delta": True})
        renderer.handle_event({"kind": "thinking", "text": "module layout", "delta": True})
        renderer.handle_event({"kind": "tool", "text": "shell: scripts/test", "tool_id": "c1"})
        long_output = "\n".join(f"line-{i}: " + ("x" * 120) for i in range(20))
        renderer.handle_event({"kind": "tool_result", "tool_id": "c1", "ok": True, "text": long_output})
        renderer.handle_event({"kind": "tool_result", "tool_id": "c2", "ok": False, "text": "exit 1"})
        renderer.handle_event({"kind": "text", "text": "Hello ", "delta": True})
        renderer.handle_event({"kind": "text", "text": "world!", "delta": True})
        renderer.handle_event({"kind": "usage", "data": {"input_tokens": 100, "cached_tokens": 25, "output_tokens": 40}})
        renderer.handle_event({"kind": "status", "text": "Verifying diff"})
        renderer.handle_event({"kind": "error", "text": "transient warning"})
        renderer.finish("completed", usage={"input_tokens": 100, "cached_tokens": 25, "output_tokens": 40}, duration_s=1.5)

        out = buf.getvalue()
        self.assertIn("\x1b]0;gpt-5.4 (high) · Phase 1\x07", out)
        self.assertIn("Runweld worker started.", out)
        self.assertIn("Provider process started.", out)
        self.assertIn("session: sess-123", out)
        self.assertIn("[thinking] Checking module layout", out)
        self.assertIn("▸ shell: scripts/test", out)
        self.assertIn("✓", out)
        self.assertIn("✕ exit 1", out)
        self.assertIn("Hello world!\n", out)
        self.assertIn("tokens: in=100 cached=25 out=40", out)
        self.assertIn("[error] transient warning", out)
        self.assertIn("Runweld worker completed. Result saved.", out)
        # Huge tool output was bounded (line-15 must not appear)
        self.assertNotIn("line-15:", out)

        records = _parse_osc7501_all(out)
        states_msgs = [(r["state"], r.get("msg")) for r in records]
        self.assertIn(("working", "Starting worker"), states_msgs)
        self.assertIn(("working", "Provider started"), states_msgs)
        self.assertIn(("working", "Session ready"), states_msgs)
        self.assertIn(("working", "shell: scripts/test"), states_msgs)
        self.assertIn(("error", "transient warning"), states_msgs)
        self.assertEqual(records[-1]["state"], "done")
        self.assertEqual(records[-1]["app"], "codex")
        self.assertEqual(records[-1]["title"], "gpt-5.4 (high) · Phase 1")

    def test_worker_stream_renderer_hardening_and_non_delta_events(self):
        buf = io.StringIO()
        renderer = WorkerStreamRenderer(
            title="gpt-5.4 · Review\x9b31m\x85",
            app="codex=evil\x80",
            role="reviewer",
            subkey="review-cycle-1",
            provider="codex",
            model="gpt-5.4",
            stream=buf,
            osc_enabled=True,
            record_id="id=1:2\x9f",
        )
        renderer.start()
        # Standalone "\n" thinking delta when not inside a thinking delta must NOT print an empty "[thinking] " line
        renderer.handle_event({"kind": "thinking", "text": "\n", "delta": True})
        renderer.handle_event({"kind": "thinking", "text": "   \n", "delta": True})
        # Non-delta thinking and non-delta text
        renderer.handle_event({"kind": "thinking", "text": "Non-delta thought\x85line2", "delta": False})
        renderer.handle_event({"kind": "text", "text": "Full message\x9b32m body", "delta": False})
        # Non-numeric / bool usage values must NOT raise
        renderer.handle_event({"kind": "usage", "data": {"input_tokens": "bad", "cached_tokens": True, "output_tokens": None}})
        renderer.handle_event({"kind": "usage", "data": {"input_tokens": "12", "cached_tokens": "3", "output_tokens": 4}})
        renderer.finish("failed", detail="failed\x80\x9f detail")

        out = buf.getvalue()
        self.assertNotIn("[thinking] \x1b[0m\n", out)
        self.assertNotIn("[thinking] \n", out)
        self.assertIn("[thinking] Non-delta thought", out)
        self.assertIn("Full message body\n", out)
        self.assertIn("tokens: in=12 cached=3 out=4\n", out)
        self.assertNotIn("\x80", out)
        self.assertNotIn("\x85", out)
        self.assertNotIn("\x9b", out)
        self.assertNotIn("\x9f", out)

        records = _parse_osc7501_all(out)
        self.assertEqual(records[-1]["state"], "error")
        self.assertEqual(records[-1]["app"], "codexevil")
        self.assertEqual(records[-1]["id"], "id12")
        self.assertNotIn("=", records[-1]["id"])
        self.assertEqual(records[-1]["msg"], "failed detail")

    def test_shorten_paths_boundaries_priority_metachars_and_aliases(self):
        home = "/Users/alice"
        cwd = "/Users/alice/Projects/demo-wt"

        # Worktree inside $HOME: cwd wins over $HOME; outside worktree shortens to ~
        self.assertEqual(shorten_paths(f"read: {cwd}/lib/ui.py", cwd=cwd, home=home), "read: ./lib/ui.py")
        self.assertEqual(shorten_paths(f"ls {cwd}/", cwd=cwd, home=home), "ls ./")
        self.assertEqual(shorten_paths(cwd, cwd=cwd, home=home), ".")
        self.assertEqual(shorten_paths(home, cwd=cwd, home=home), "~")
        self.assertEqual(shorten_paths(f"cat {home}/notes.md", cwd=cwd, home=home), "cat ~/notes.md")
        self.assertEqual(shorten_paths(f"ls {home}/", cwd=cwd, home=home), "ls ~/")

        # When cwd == home, cwd (".") wins the tie over home ("~")
        self.assertEqual(shorten_paths(f"{home}/src/app.py", cwd=home, home=home), "./src/app.py")
        self.assertEqual(shorten_paths(home, cwd=home, home=home), ".")

        # Sibling prefixes must NOT match cwd (fall through to ~ when under $HOME)
        self.assertEqual(
            shorten_paths(f"read: {cwd}-2/lib/ui.py", cwd=cwd, home=home),
            "read: ~/Projects/demo-wt-2/lib/ui.py",
        )
        self.assertEqual(
            shorten_paths(f"read: {cwd}_bak/a.py", cwd=cwd, home=home),
            "read: ~/Projects/demo-wt_bak/a.py",
        )
        self.assertEqual(
            shorten_paths(f"read: {cwd}.git/HEAD", cwd=cwd, home=home),
            "read: ~/Projects/demo-wt.git/HEAD",
        )
        self.assertEqual(
            shorten_paths(f"read: {home}-other/file.txt", cwd=cwd, home=home),
            f"read: {home}-other/file.txt",
        )

        # Embedded prefixes and URI schemes must remain untouched
        self.assertEqual(shorten_paths(f"/other{cwd}/lib", cwd=cwd, home=home), f"/other{cwd}/lib")
        self.assertEqual(shorten_paths(f"file://{home}/x", cwd=cwd, home=home), f"file://{home}/x")
        self.assertEqual(
            shorten_paths(f"https://example.com{cwd}/x", cwd=cwd, home=home),
            f"https://example.com{cwd}/x",
        )

        # Common shell/flag/quote/colon delimiters shorten cleanly
        self.assertEqual(shorten_paths(f"--dir={cwd}/src", cwd=cwd, home=home), "--dir=./src")
        self.assertEqual(shorten_paths(f'"{cwd}/a.py"', cwd=cwd, home=home), '"./a.py"')
        self.assertEqual(
            shorten_paths(f"PYTHONPATH={cwd}/src:{home}/lib", cwd=cwd, home=home),
            "PYTHONPATH=./src:~/lib",
        )
        self.assertEqual(shorten_paths(f"cd ({cwd})", cwd=cwd, home=home), "cd (.)")

        # Regex metacharacters and spaces in paths are handled safely
        weird_home = "/Users/a.b+c(1)[2]"
        weird_cwd = f"{weird_home}/my repo [v1]+(test)"
        self.assertEqual(
            shorten_paths(f'pytest "{weird_cwd}/tests/t.py" "{weird_home}/cfg.toml"', cwd=weird_cwd, home=weird_home),
            'pytest "./tests/t.py" "~/cfg.toml"',
        )

        # Disabling home shortening via home="" or HOME=""
        self.assertEqual(shorten_paths(f"cat {home}/x.txt", cwd="", home=""), f"cat {home}/x.txt")
        with patch.dict(os.environ, {"HOME": ""}, clear=False):
            self.assertEqual(shorten_paths(f"cat {home}/x.txt", cwd=""), f"cat {home}/x.txt")

        # Root and relative paths are safely ignored
        self.assertEqual(shorten_paths("/usr/bin/env", cwd="/", home="/"), "/usr/bin/env")
        self.assertEqual(
            shorten_paths("relative/path/file.py", cwd="relative/path", home="relative"),
            "relative/path/file.py",
        )

        # encode_osc7501 remains pure (no implicit path rewriting)
        with patch.dict(os.environ, {"HOME": home}, clear=False):
            pure_rec = _parse_osc7501_all(encode_osc7501("working", msg=f"read: {home}/secret.txt"))[0]
            self.assertEqual(pure_rec["msg"], f"read: {home}/secret.txt")

        # macOS /private/tmp alias (both directions)
        if os.path.realpath("/tmp") == "/private/tmp":
            self.assertEqual(
                shorten_paths("shell: pytest /tmp/rw-alias-wt/tests/test_a.py", cwd="/private/tmp/rw-alias-wt", home=""),
                "shell: pytest ./tests/test_a.py",
            )
            self.assertEqual(
                shorten_paths("shell: pytest /private/tmp/rw-alias-wt/tests/test_a.py", cwd="/tmp/rw-alias-wt", home=""),
                "shell: pytest ./tests/test_a.py",
            )

    def test_worker_stream_renderer_shortens_before_truncation_with_long_cwd(self):
        long_home = "/Users/alice/" + ("workspace-" * 4) + "home"
        long_cwd = long_home + "/" + ("nested-directory-" * 8) + "worktree"
        self.assertGreater(len(long_cwd), 160)

        buf = io.StringIO()
        renderer = WorkerStreamRenderer(
            title="gpt-5.4 · Phase 1",
            app="codex",
            role="implementer",
            subkey="phase-1",
            provider="codex",
            model="gpt-5.4",
            cwd=long_cwd,
            home=long_home,
            stream=buf,
            osc_enabled=True,
        )
        # Banner cwd stays capped at 160, while path shortening rules use raw un-truncated cwd
        self.assertLessEqual(len(renderer.cwd), 160)
        renderer.start(msg=f"Starting in {long_cwd}/workspace")
        tool_cmd = f"shell: pytest {long_cwd}/tests/test_tail_args.py -k test_shortening_preserves_tail"
        renderer.handle_event({"kind": "tool", "text": tool_cmd})
        renderer.handle_event({"kind": "status", "text": f"Checking {long_cwd}/src/module.py against {long_home}/ref.json"})
        renderer.handle_event({"kind": "error", "text": f"Failed reading {long_cwd}/src/broken_file.py: exit 2"})
        renderer.finish("failed", detail=f"Command failed in {long_cwd}/scripts/verify.py --strict")

        out = buf.getvalue()
        # PTY stdout stays un-shortened (with existing truncation bounds)
        self.assertIn(f"▸ shell: pytest {long_cwd[:100]}", out)
        self.assertNotIn("▸ shell: pytest ./tests/test_tail_args.py", out)

        records = _parse_osc7501_all(out)
        msgs = [r.get("msg", "") for r in records]
        self.assertIn("Starting in ./workspace", msgs)
        self.assertIn("shell: pytest ./tests/test_tail_args.py -k test_shortening_preserves_tail", msgs)
        self.assertIn("Checking ./src/module.py against ~/ref.json", msgs)
        self.assertIn("Failed reading ./src/broken_file.py: exit 2", msgs)
        self.assertEqual(records[-1]["msg"], "Command failed in ./scripts/verify.py --strict")
        for rec in records:
            self.assertNotIn(long_cwd, rec.get("msg", ""))
            self.assertLessEqual(len(rec.get("msg", "")), 140)

    def test_format_worker_slug_and_worker_name_invariants(self):
        cases = [
            ("implementer", "phase-1", "phase-1"),
            ("implementer", "phase-2-repair-1", "phase-2-r1"),
            ("implementer", "round-2", "round-2"),
            ("implementer", "fix-c1-2", "fix-c1-2"),
            ("reviewer", "review-cycle-1-initial", "review-c1"),
            ("reviewer", "review-c1", "review-c1"),
            ("verifier", "verify-c1", "verify-c1"),
            ("verifier", "verify-cycle-2", "verify-c2"),
            ("judge", "judge-c1", "judge-c1"),
            ("judge", "judge-c2-v2", "judge-c2-v2"),
            ("judge", "judge-cycle-2-v3", "judge-c2-v3"),
            ("judge", "judge-c2-v2-repair-1", "judge-c2-v2-r1"),
            ("lander", "land-c1", "land-c1"),
            ("lander", "land-cycle-1", "land-c1"),
            ("scout", "scout-1-auth-flow", "scout-auth-flow"),
            ("scout", "scout-auth-flow", "scout-auth-flow"),
            ("scout", "scout-1-!!!", "scout"),
            ("planner", "planner", "planner"),
            ("planner", "prep-1", "planner"),
            ("planner", "draft-plan", "planner"),
            ("planner", "draft-spec", "planner"),
            ("planner", "plan-draft", "planner"),
            ("planner", "draft-plan-repair-2", "planner-r2"),
            ("prototyper", "prototyper", "prototyper"),
            ("prototyper", "prototyper-1", "prototyper"),
            ("reporter", "reporter", "reporter"),
            ("reporter", "final-report-abc123", "reporter"),
            ("implementer", "Custom_Subkey!", "custom-subkey"),
            ("implementer", "", "implementer"),
            ("", "", "worker"),
            ("!!!", "---", "worker"),
        ]
        for role, subkey, expected in cases:
            with self.subTest(role=role, subkey=subkey):
                slug = format_worker_slug(role, subkey)
                self.assertEqual(slug, expected)
                self.assertRegex(slug, r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

        # _JUDGE_RE optional -v group must keep format_worker_title returning "Judge · C2" unchanged
        self.assertEqual(
            format_worker_title("judge", "judge-c2-v2", "gemini-4-neon", "high"),
            "gemini-4-neon (high) · Judge · C2",
        )
        self.assertEqual(
            format_worker_title("judge", "judge-cycle-2-v3", "gemini-4-neon", ""),
            "gemini-4-neon · Judge · C2",
        )

        # Runner preview slicing keeps >140-char long-path commands up to 320 chars
        long_path = "/Users/alice/" + ("deep-dir/" * 15) + "src/target_file.py"
        self.assertGreater(len(long_path), 140)
        agy_desc = _describe_tool("run_command", {"CommandLine": f"pytest {long_path} -k my_tail"})
        self.assertIn("target_file.py -k my_tail", agy_desc)
        agy_path_desc = _describe_tool("read_file", {"Path": long_path})
        self.assertTrue(agy_path_desc.endswith("target_file.py"))
        oc_desc = _describe_opencode_tool("bash", {"input": {"command": f"pytest {long_path} -k my_tail"}})
        self.assertIn("target_file.py -k my_tail", oc_desc)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()

            proj = ProjectRef(1, FactoryRef("work", root), "demo", root / "repo")
            task_a = TaskRef(1, proj, "task-a", "task-a", root / "task-a", root / "wt-a")
            task_b = TaskRef(2, proj, "task-b", "task-b", root / "task-b", root / "wt-b")

            n1 = worker.worker_name(task_a, 1, role="implementer", subkey="phase-1")
            n2 = worker.worker_name(task_a, 2, role="implementer", subkey="phase-1")
            n_other_task = worker.worker_name(task_b, 1, role="implementer", subkey="phase-1")
            self.assertTrue(n1.startswith("phase-1-a1-"), n1)
            self.assertNotEqual(n1, n2)
            self.assertNotEqual(n1, n_other_task)
            self.assertRegex(n1, r"^[a-z0-9_-]{1,32}$")

            # Long scout slug trims cleanly without trailing hyphen before -a<id>-<6hex>
            long_scout = worker.worker_name(
                task_a, 12, role="scout", subkey="scout-1-very-long-architecture-discovery-slug"
            )
            self.assertRegex(long_scout, r"^[a-z0-9_-]{1,32}$")
            self.assertNotIn("--a12-", long_scout)
            self.assertTrue(long_scout.startswith("scout-"), long_scout)

            # Hyphen right at the trim boundary is stripped before appending suffix
            boundary_name = worker.worker_name(
                task_a, 1, role="scout", subkey="scout-1-abcdefghijklmno-extra"
            )
            self.assertRegex(boundary_name, r"^[a-z0-9_-]{1,32}$")
            self.assertNotIn("--a1-", boundary_name)

            # Huge attempt_id triggers w-<30hex> fallback while preserving <=32-char invariant
            huge = worker.worker_name(task_a, 10**25, role="implementer", subkey="phase-1")
            self.assertRegex(huge, r"^w-[a-f0-9]{30}$")
            self.assertEqual(len(huge), 32)


class OpencodeToolEnrichmentTests(unittest.TestCase):
    def test_describe_opencode_tool_extracts_inputs(self):
        self.assertEqual(
            _describe_opencode_tool("bash", {"input": {"command": "scripts/test\nsecond line"}}),
            "bash: scripts/test",
        )
        self.assertEqual(
            _describe_opencode_tool("read", {"input": {"filePath": "src/runweld/engine/worker.py"}}),
            "read: src/runweld/engine/worker.py",
        )
        self.assertEqual(
            _describe_opencode_tool("edit", {"input": {"path": "docs/spec/build.md"}}),
            "edit: docs/spec/build.md",
        )
        self.assertEqual(
            _describe_opencode_tool("view", {"input": {"file_path": "README.md"}}),
            "view: README.md",
        )
        self.assertEqual(
            _describe_opencode_tool("grep", {"input": {"pattern": "encode_osc7501"}}),
            "grep: encode_osc7501",
        )
        self.assertEqual(
            _describe_opencode_tool("search", {"input": {"query": "herdr osc 7501"}}),
            "search: herdr osc 7501",
        )
        self.assertEqual(
            _describe_opencode_tool("webfetch", {"input": {"url": "https://example.invalid/doc"}}),
            "webfetch: https://example.invalid/doc",
        )
        self.assertEqual(
            _describe_opencode_tool("task", {"input": {"description": "inspect tests"}}),
            "task: inspect tests",
        )
        self.assertEqual(
            _describe_opencode_tool("custom", {"title": "fallback title"}),
            "custom: fallback title",
        )
        self.assertEqual(_describe_opencode_tool("noop", {}), "noop")
        # Non-dict state and non-dict input must fall back cleanly
        self.assertEqual(_describe_opencode_tool("bash", None), "bash")  # type: ignore[arg-type]
        self.assertEqual(_describe_opencode_tool("bash", "not-a-dict"), "bash")  # type: ignore[arg-type]
        self.assertEqual(_describe_opencode_tool("bash", 123), "bash")  # type: ignore[arg-type]
        self.assertEqual(_describe_opencode_tool("read", {"input": "raw-string"}), "read")
        self.assertEqual(_describe_opencode_tool("read", {"input": [1, 2, 3]}), "read")

    def test_opencode_runner_emits_enriched_tool_events(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_oc = tmp / "fake-opencode"
            fake_oc.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('opencode 2.1.0'); sys.exit(0)\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type': 'step_start', 'sessionID': 'oc-1'}), flush=True)\n"
                "print(json.dumps({'type': 'tool_use', 'sessionID': 'oc-1', 'part': {\n"
                "    'tool': 'bash', 'callID': 't1',\n"
                "    'state': {'status': 'completed', 'input': {'command': 'pytest -q'}, 'output': '1 passed'}\n"
                "}}), flush=True)\n"
                "print(json.dumps({'type': 'tool_use', 'sessionID': 'oc-1', 'part': {\n"
                "    'tool': 'read', 'callID': 't2',\n"
                "    'state': {'status': 'completed', 'input': {'filePath': 'src/app.py'}, 'output': 'ok'}\n"
                "}}), flush=True)\n"
                "print(json.dumps({'type': 'text', 'sessionID': 'oc-1', 'part': {'text': 'done'}}), flush=True)\n"
                "print(json.dumps({'type': 'step_finish', 'sessionID': 'oc-1', 'part': {'tokens': {'input': 5, 'output': 2}}}), flush=True)\n",
                encoding="utf-8",
            )
            fake_oc.chmod(0o755)
            events = []
            res = asyncio.run(
                OpencodeRunner().run(
                    RunRequest(prompt="go", cwd=tmp, binary_override=str(fake_oc)),
                    on_event=events.append,
                )
            )
            self.assertTrue(res.ok)
            tool_texts = [ev.text for ev in events if ev.kind == "tool"]
            self.assertEqual(tool_texts, ["bash: pytest -q", "read: src/app.py"])


class HerdrHierarchyAndTimelineTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="rw-osc7501-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name).resolve()
        self.state_dir = init_state_env(self.root)
        self.hc_bin = os.environ["RUNWELD_HC_BIN"]
        self.repo = make_repo(self.root)
        onboard_repo(self.repo, state_dir=self.state_dir)
        run_cli(
            ["task", "start", "obs-demo", "--goal", "Verify Herdr OSC 7501 hierarchy"],
            cwd=self.repo,
            state_dir=self.state_dir,
            check=True,
        )
        project = db.get_project_by_key("work", "project")
        assert project is not None
        self.task, _ = db.get_task(project.id, "obs-demo")
        self.addCleanup(lambda: close_task_terminal(self.task, force_check_workers=False))

    def _make_fake_codex(self, *, secret: str = "top-secret-token-999", hold_path: Path | None = None) -> Path:
        exe = self.root / f"fake-codex-{time.time_ns()}"
        hold_line = (
            f"while pathlib.Path({str(hold_path)!r}).exists(): time.sleep(0.05)\n" if hold_path else ""
        )
        exe.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys, time\n"
            "sys.stdin.read()\n"
            + hold_line
            + "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr-obs-1'}), flush=True)\n"
            + "print(json.dumps({'type': 'item.started', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'scripts/check'}}), flush=True)\n"
            + "print(json.dumps({'type': 'item.completed', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'scripts/check', 'exit_code': 0, 'aggregated_output': 'all checks passed'}}), flush=True)\n"
            + f"print(json.dumps({{'type': 'item.started', 'item': {{'id': 'c2', 'type': 'command_execution', 'command': 'curl -H {secret} https://x'}}}}), flush=True)\n"
            + "print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'Implemented cleanly'}}), flush=True)\n"
            + "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 50, 'output_tokens': 20, 'cached_input_tokens': 10}}), flush=True)\n",
            encoding="utf-8",
        )
        exe.chmod(0o755)
        return exe

    def test_fake_hc_rejects_semicolon_and_non_base64_osc7501(self):
        hc_dir = self.state_dir / "fake-hc"
        hc_dir.mkdir(parents=True, exist_ok=True)
        (hc_dir / "t99.json").write_text(
            json.dumps(
                {
                    "address": "t99",
                    "name": "osc-check",
                    "state": "live",
                    "labels": {},
                    "cwd": str(self.root),
                    "argv": ["sh"],
                    "pid": os.getpid(),
                }
            ),
            encoding="utf-8",
        )
        # Semicolon-separated and non-base64 title/msg MUST be rejected just like real hc
        (hc_dir / "t99.out").write_text(
            "\x1b]7501;state=working;app=codex\x1b\\"
            "\x1b]7501;state=working:app=codex:title=not valid base64!!!\x1b\\"
            "\x1b]7501;state=working:app=codex:msg=also not base64!!!\x1b\\"
            "\x1b]7501;state=working:kind=question:app=codex\x1b\\",
            encoding="utf-8",
        )
        term = hc_get_terminal(self.hc_bin, "t99")
        self.assertIsNotNone(term)
        self.assertNotIn("status", term, f"malformed OSC 7501 should be rejected: {term}")

        # Valid colon-base64 OSC 7501 + OSC 0 MUST parse cleanly
        (hc_dir / "t99.out").write_text(
            encode_osc0_title("Valid Title")
            + encode_osc7501("working", app="codex", title="Valid Title", msg="Running check"),
            encoding="utf-8",
        )
        term2 = hc_get_terminal(self.hc_bin, "t99")
        self.assertEqual(term2["title"], "Valid Title")
        self.assertEqual(term2["status"]["state"], "working")
        self.assertEqual(term2["status"]["app"], "codex")
        self.assertEqual(term2["status"]["title"], "Valid Title")
        self.assertEqual(term2["status"]["msg"], "Running check")
        self.assertTrue(term2["status"]["reported"])
        self.assertEqual(len(term2["records"]), 1)

    def test_fake_hc_get_skips_a_terminal_removed_during_lookup(self):
        """Keep fixture lookup independent of terminal cleanup [validation#portable-default]."""
        hc_dir = self.state_dir / "fake-hc"
        hc_dir.mkdir(parents=True, exist_ok=True)
        target = {"address": "t98", "name": "target", "state": "live"}
        (hc_dir / "t98.json").write_text(json.dumps(target))
        removed = hc_dir / "t99.json"
        removed_exit = removed.with_suffix(".exit")
        read_text = Path.read_text

        for remove_on_read in (removed, removed_exit):
            def read_during_removal(path, *args, _target=remove_on_read, **kwargs):
                if path == _target:
                    removed.unlink()
                    removed_exit.unlink()
                return read_text(path, *args, **kwargs)

            with self.subTest(remove_on_read=remove_on_read.name):
                removed.write_text(json.dumps({**target, "address": "t99"}))
                removed_exit.write_text("0")
                with (
                    patch.object(Path, "read_text", read_during_removal),
                    patch.object(sys, "argv", [self.hc_bin, "get", "target", "--json"]),
                    patch("sys.stdout", new_callable=io.StringIO) as out,
                ):
                    fake_hc.main()
                self.assertEqual(json.loads(out.getvalue()), target)

    def test_three_level_hierarchy_redaction_and_cleanup(self):
        secret = "super-secret-api-key-98765"
        write_local_secrets(self.task.project, env={"API_KEY": secret})
        hold = self.root / "hold-worker"
        hold.touch()
        fake_codex = self._make_fake_codex(secret=secret, hold_path=hold)

        attempt = db.insert_attempt(
            self.task.pk,
            stage="build",
            subkey="phase-1",
            role="implementer",
            provider="codex",
            model="gpt-5.4",
            effort="high",
            status="running",
            owner_pid=os.getpid(),
        )
        req = RunRequest(
            prompt="Implement phase 1",
            cwd=self.task.worktree,
            model="gpt-5.4",
            effort="high",
            binary_override=str(fake_codex),
            env={"API_KEY": secret},
        )

        async def run_and_inspect():
            run_task = asyncio.create_task(worker.run_worker(self.task, attempt, req, None))
            ready_path = worker.worker_result_path(self.task, attempt["id"]).with_name("ready.json")
            deadline = time.monotonic() + 10.0
            while not ready_path.is_file() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            self.assertTrue(ready_path.is_file(), "worker did not become ready")

            ready = json.loads(ready_path.read_text(encoding="utf-8"))
            child_addr = ready["address"]
            root_meta = json.loads(task_terminal_meta_path(self.task).read_text(encoding="utf-8"))
            root_addr = root_meta["address"]

            # Inspect live root and child via fake_hc
            root_term = hc_get_terminal(self.hc_bin, root_addr)
            child_term = hc_get_terminal(self.hc_bin, child_addr)
            self.assertIsNotNone(root_term)
            self.assertIsNotNone(child_term)

            # Level 2 root task terminal assertions
            self.assertEqual(root_term["labels"]["herdr.space"], HERDR_SPACE)
            self.assertEqual(root_term["labels"]["herdr.tab"], f"tab-{herdr_terminal_name(self.task)}")
            self.assertEqual(root_term["labels"]["runweld.task"], self.task.full_id)
            self.assertEqual(root_term["labels"]["runweld.role"], "orchestrator")
            self.assertEqual(root_term["title"], self.task.task_id)
            self.assertEqual(root_term["status"]["app"], "runweld")
            self.assertEqual(root_term["status"]["title"], self.task.task_id)
            self.assertTrue(root_term["status"]["reported"])

            # Level 3 child worker terminal assertions
            self.assertTrue(child_term["name"].startswith(f"phase-1-a{attempt['id']}-"), child_term["name"])
            self.assertRegex(child_term["name"], r"^[a-z0-9_-]{1,32}$")
            self.assertEqual(
                child_term["name"],
                worker.worker_name(self.task, attempt["id"], role="implementer", subkey="phase-1"),
            )
            self.assertEqual(child_term["parent"], root_addr)
            self.assertNotIn("herdr.space", child_term["labels"])
            self.assertNotIn("herdr.tab", child_term["labels"])
            self.assertEqual(child_term["labels"]["runweld.task"], self.task.full_id)
            self.assertEqual(child_term["labels"]["runweld.tab"], f"tab-{herdr_terminal_name(self.task)}")
            self.assertEqual(child_term["title"], "gpt-5.4 (high) · Phase 1")
            self.assertEqual(child_term["status"]["app"], "codex")
            self.assertEqual(child_term["status"]["title"], "gpt-5.4 (high) · Phase 1")
            self.assertTrue(child_term["status"]["reported"])

            # close_task_terminal MUST refuse while live child worker exists!
            self.assertFalse(close_task_terminal(self.task, final_state="done", final_msg="Premature"))
            self.assertIsNotNone(hc_get_terminal(self.hc_bin, root_addr))

            # Release worker and wait for completion
            hold.unlink()
            res = await run_task
            self.assertTrue(res.ok, res)
            return root_addr, child_addr

        root_addr, child_addr = asyncio.run(run_and_inspect())

        # Verify final OSC 7501 & secret redaction in PTY output + OSC 7501 base64 payloads!
        child_out = (self.state_dir / "fake-hc" / f"{child_addr}.out").read_text(encoding="utf-8")
        self.assertNotIn(secret, child_out)
        osc_records = _parse_osc7501_all(child_out)
        self.assertTrue(osc_records)
        for rec in osc_records:
            self.assertNotIn(secret, rec.get("msg", ""))
            self.assertNotIn(secret, rec.get("title", ""))
        self.assertEqual(osc_records[-1]["state"], "done")
        self.assertIn("▸ shell: scripts/check", child_out)
        self.assertIn("▸ [redacted]", child_out)
        self.assertIn("Implemented cleanly", child_out)

        child_term_done = hc_get_terminal(self.hc_bin, child_addr)
        self.assertEqual(child_term_done["status"]["state"], "done")
        self.assertEqual(child_term_done["status"]["app"], "codex")

        # Parent-nested identity check rejects tampered parent or unexpected herdr.space
        child_json_path = self.state_dir / "fake-hc" / f"{child_addr}.json"
        saved_child_json = json.loads(child_json_path.read_text(encoding="utf-8"))
        db.finish_attempt(attempt["id"], status="done", result_json={"status": "done"})
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET applied_at = 'committed' WHERE id = ?", (attempt["id"],))
        # Wait for fake_hc to write .exit
        deadline = time.monotonic() + 5.0
        while not child_json_path.with_suffix(".exit").exists() and time.monotonic() < deadline:
            time.sleep(0.05)

        for tamper in (
            {**saved_child_json, "parent": "t999"},
            {**saved_child_json, "labels": {**saved_child_json["labels"], "herdr.space": "runweld"}},
            {**saved_child_json, "labels": {**saved_child_json["labels"], "runweld.tab": "tab-wrong"}},
        ):
            child_json_path.write_text(json.dumps(tamper), encoding="utf-8")
            self.assertFalse(worker.cleanup_applied_worker(self.task, attempt["id"]))
            self.assertTrue(child_json_path.exists())

        child_json_path.write_text(json.dumps(saved_child_json), encoding="utf-8")
        # The idle process can exit while both terminals remain available for cleanup.
        self.assertFalse(close_task_terminal(self.task, final_state="done", final_msg="Wait for child"))
        self.assertEqual(hc_get_terminal(self.hc_bin, root_addr)["state"], "finished")
        self.assertIsNotNone(hc_get_terminal(self.hc_bin, child_addr))

        self.assertTrue(worker.cleanup_applied_worker(self.task, attempt["id"]))
        self.assertIsNone(hc_get_terminal(self.hc_bin, child_addr))

        # Now no live or retained child workers remain -> close_task_terminal cleans up root cleanly!
        self.assertTrue(close_task_terminal(self.task, final_state="done", final_msg="All done"))
        self.assertIsNone(hc_get_terminal(self.hc_bin, root_addr))
        self.assertFalse(task_terminal_meta_path(self.task).exists())

    def test_shell_check_timeline_events_rendered_in_root_terminal(self):
        secret = "check-secret-value-4242"
        write_local_secrets(self.task.project, env={"CHECK_SECRET": secret})
        root_addr = ensure_task_terminal(
            self.task,
            self.hc_bin,
            core_id="fixture",
            cwd=self.task.worktree,
            stage="review",
            msg="Running checks",
        )
        self.assertIsNotNone(root_addr)
        self.assertRegex(task_terminal_name(self.task), r"^[a-z0-9_-]{1,32}$")

        head = git_run(["rev-parse", "HEAD"], cwd=self.task.worktree)
        with db.mutate_task_state(self.task.pk) as st:
            st["stage"] = "review"
            st["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
            st["run"]["checks"]["required"] = ["echo check-ok"]

        orch = TaskOrchestrator(owner_kind="cli")
        ok, _ = db.acquire_task_lease(self.task.pk, owner_pid=os.getpid(), worktree_path=str(self.task.worktree))
        self.assertTrue(ok)
        try:
            res = asyncio.run(
                orch._run_shell_check(
                    self.task,
                    db.load_task_state(self.task.pk),
                    cycle_id=1,
                    cmd_str="echo check-ok",
                    cur_head=head,
                    cancel_event=asyncio.Event(),
                )
            )
            self.assertEqual(res["exit"], 0)
        finally:
            db.release_task_lease(self.task.pk, owner_pid=os.getpid())

        # Also test secret redaction in timeline events
        append_task_timeline(self.task, {"kind": "status", "msg": f"leaked {secret}"})

        timeline_raw = task_timeline_path(self.task).read_text(encoding="utf-8")
        self.assertNotIn(secret, timeline_raw)
        entries = [json.loads(line) for line in timeline_raw.splitlines() if line.strip()]
        kinds = [e["kind"] for e in entries]
        self.assertIn("check.started", kinds)
        self.assertIn("check.finished", kinds)

        # Wait briefly for task_terminal tail loop (0.25s) to render timeline lines to PTY
        out_path = self.state_dir / "fake-hc" / f"{root_addr}.out"
        deadline = time.monotonic() + 3.0
        root_out = ""
        while time.monotonic() < deadline:
            root_out = out_path.read_text(encoding="utf-8")
            if "Check (exit 0): echo check-ok" in root_out and "[redacted]" in root_out:
                break
            time.sleep(0.1)
        self.assertIn("Check: echo check-ok", root_out)
        self.assertIn("Check (exit 0): echo check-ok", root_out)
        self.assertNotIn(secret, root_out)

        root_term = hc_get_terminal(self.hc_bin, root_addr)
        self.assertEqual(root_term["status"]["app"], "runweld")
        self.assertNotIn(secret, root_term["status"].get("msg", ""))

        self.assertTrue(close_task_terminal(self.task, final_state="done", final_msg="Checks complete"))
        self.assertIsNone(hc_get_terminal(self.hc_bin, root_addr))

    def test_graceful_standalone_fallback_when_task_terminal_disabled(self):
        fake_codex = self._make_fake_codex()
        attempt = db.insert_attempt(
            self.task.pk,
            stage="build",
            subkey="phase-2",
            role="implementer",
            provider="codex",
            model="gpt-5.4",
            status="running",
            owner_pid=os.getpid(),
        )
        req = RunRequest(
            prompt="Standalone run", cwd=self.task.worktree, model="gpt-5.4", binary_override=str(fake_codex)
        )
        with patch.dict(os.environ, {"RUNWELD_DISABLE_TASK_TERMINAL": "1"}):
            res = asyncio.run(worker.run_worker(self.task, attempt, req, None))
        self.assertTrue(res.ok, res)
        ready = json.loads(worker.worker_result_path(self.task, attempt["id"]).with_name("ready.json").read_text())
        term = hc_get_terminal(self.hc_bin, ready["address"])
        self.assertNotIn("parent", term)
        self.assertEqual(term["labels"]["herdr.space"], HERDR_SPACE)
        self.assertEqual(term["labels"]["herdr.tab"], f"tab-{herdr_terminal_name(self.task)}")
        self.assertEqual(term["title"], "gpt-5.4 · Phase 2")
        self.assertEqual(term["status"]["state"], "done")

    def test_parallel_ensure_task_terminal_deduplicates_single_root(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(
                    ensure_task_terminal,
                    self.task,
                    self.hc_bin,
                    core_id="fixture",
                    cwd=self.task.worktree,
                    stage="build",
                    msg=f"Phase {i}",
                )
                for i in range(4)
            ]
            addrs = [f.result(timeout=15) for f in futs]
        self.assertTrue(all(a and a == addrs[0] for a in addrs), addrs)
        ls_out = json.loads(subprocess.check_output([self.hc_bin, "ls", "--all", "--json"], text=True))
        roots = [t for t in ls_out["terminals"] if t.get("labels", {}).get("runweld.role") == "orchestrator"]
        self.assertEqual(len(roots), 1, roots)
        self.assertEqual(roots[0]["address"], addrs[0])
        self.assertTrue(close_task_terminal(self.task, final_state="done", final_msg="Done"))

    def test_close_task_terminal_rejects_tampered_identity_without_kill_or_rm(self):
        root_addr = ensure_task_terminal(
            self.task,
            self.hc_bin,
            core_id="fixture",
            cwd=self.task.worktree,
            stage="build",
            msg="Active",
        )
        self.assertIsNotNone(root_addr)
        hc_dir = self.state_dir / "fake-hc"
        term_path = hc_dir / f"{root_addr}.json"
        saved_term = json.loads(term_path.read_text(encoding="utf-8"))
        rm_calls = hc_dir / "rm.calls"
        rm_calls.unlink(missing_ok=True)

        # Mismatched core_id
        with patch.dict(os.environ, {"RUNWELD_TEST_HC_CORE_ID": "foreign-core"}):
            self.assertFalse(close_task_terminal(self.task, final_state="idle", final_msg="Nope"))
        # Mismatched nonce, pid, argv, cwd
        for tampered in (
            {**saved_term, "labels": {**saved_term["labels"], "runweld.task_nonce": "wrong-nonce"}},
            {**saved_term, "pid": saved_term["pid"] + 99999},
            {**saved_term, "argv": ["foreign-cmd"]},
            {**saved_term, "cwd": "/tmp/foreign-cwd"},
        ):
            term_path.write_text(json.dumps(tampered), encoding="utf-8")
            self.assertFalse(close_task_terminal(self.task, final_state="idle", final_msg="Nope"))

        # Zero hc rm calls and root process is still live
        self.assertFalse(rm_calls.exists(), "tampered root terminal reached hc rm")
        term_path.write_text(json.dumps(saved_term), encoding="utf-8")
        live_term = hc_get_terminal(self.hc_bin, root_addr)
        self.assertEqual(live_term["state"], "live")
        self.assertTrue(close_task_terminal(self.task, final_state="done", final_msg="Clean"))
        self.assertIsNone(hc_get_terminal(self.hc_bin, root_addr))

    def test_prior_run_timeline_does_not_clobber_fresh_root_working_state(self):
        append_task_timeline(self.task, {"kind": "run.finished", "outcome": "stopped", "state": "idle", "msg": "Old stop"})
        append_task_timeline(self.task, {"kind": "task.blocked", "reason": "question", "msg": "Old question"})

        root_addr = ensure_task_terminal(
            self.task,
            self.hc_bin,
            core_id="fixture",
            cwd=self.task.worktree,
            stage="build",
            msg="Resuming phase 2",
        )
        self.assertIsNotNone(root_addr)
        time.sleep(0.35)
        term = hc_get_terminal(self.hc_bin, root_addr)
        self.assertEqual(term["status"]["state"], "working", term)
        self.assertEqual(term["status"]["msg"], "Resuming phase 2", term)
        out = (self.state_dir / "fake-hc" / f"{root_addr}.out").read_text(encoding="utf-8")
        self.assertIn("Old stop", out)
        self.assertTrue(close_task_terminal(self.task, final_state="done", final_msg="Finished"))

    def test_secret_redaction_across_root_msgs_pre_truncation_errors_and_split_deltas(self):
        secret = "ultra-secret-split-token-778899"
        write_local_secrets(self.task.project, env={"SPLIT_TOKEN": secret, "KEY_SECRET": "kind"})

        # 1. Pre-truncation redaction in append_task_timeline + top-level key preservation
        long_prefix = "x" * 160
        append_task_timeline(
            self.task,
            {"kind": "check.started", "cmd": f"{long_prefix} {secret}", "msg": f"{long_prefix} {secret}"},
        )
        lines = [
            json.loads(ln)
            for ln in task_timeline_path(self.task).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertEqual(lines[-1]["kind"], "check.started")
        self.assertEqual(lines[-1]["cmd"], "[redacted]")
        self.assertEqual(lines[-1]["msg"], "[redacted]")
        self.assertNotIn(secret, task_timeline_path(self.task).read_text(encoding="utf-8"))

        # 2. ensure_task_terminal(msg=...) and close_task_terminal(final_msg=...) redact secrets before writing spec.json/stop
        root_addr = ensure_task_terminal(
            self.task,
            self.hc_bin,
            core_id="fixture",
            cwd=self.task.worktree,
            stage="build",
            msg=f"Starting with {secret}",
        )
        self.assertIsNotNone(root_addr)
        spec_raw = (task_terminal._task_terminal_dir(self.task) / "spec.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, spec_raw)
        root_out_path = self.state_dir / "fake-hc" / f"{root_addr}.out"
        self.assertNotIn(secret, root_out_path.read_text(encoding="utf-8"))

        # 3. Worker result.error redaction in renderer.finish AND split delta=True chunk redaction via fake agy ACP runner
        fake_agy = self.root / "fake-agy-split"
        part1 = secret[:14]
        part2 = secret[14:]
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id')\n"
            "    meth = msg.get('method')\n"
            "    if meth == 'initialize':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}), flush=True)\n"
            "    elif meth == 'session/new':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 'agy-s1', 'models': {'availableModels': []}}}), flush=True)\n"
            "    elif meth == 'session/set_model':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
            "    elif meth == 'session/prompt':\n"
            f"        for chunk in ('Hello prefix ', {part1!r}, {part2!r}, ' trailing ok'):\n"
            "            print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': chunk}}}}), flush=True)\n"
            f"        print(json.dumps({{'jsonrpc': '2.0', 'id': mid, 'error': {{'code': -32000, 'message': 'boom with {secret}'}}}}), flush=True)\n"
            "        break\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        att = db.insert_attempt(
            self.task.pk,
            stage="build",
            subkey="phase-3",
            role="implementer",
            provider="agy",
            model="gemini-4-neon",
            status="running",
            owner_pid=os.getpid(),
        )
        req = RunRequest(
            prompt="Run split delta test",
            cwd=self.task.worktree,
            model="gemini-4-neon",
            binary_override=str(fake_agy),
            env={"SPLIT_TOKEN": secret},
        )
        res = asyncio.run(worker.run_worker(self.task, att, req, None))
        self.assertFalse(res.ok)
        self.assertNotIn(secret, res.error)
        wdir = worker.worker_result_path(self.task, att["id"]).parent
        events_raw = (wdir / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret, events_raw)
        self.assertNotIn(part1, events_raw)
        self.assertIn("[redacted]", events_raw)
        ready = json.loads((wdir / "ready.json").read_text(encoding="utf-8"))
        child_out = (self.state_dir / "fake-hc" / f"{ready['address']}.out").read_text(encoding="utf-8")
        self.assertNotIn(secret, child_out)
        self.assertNotIn(part1, child_out)
        for rec in _parse_osc7501_all(child_out):
            self.assertNotIn(secret, rec.get("msg", ""))
            self.assertNotIn(part1, rec.get("msg", ""))

        # Clean up child, then verify close_task_terminal redacts secret in final_msg before stop/OSC 7501
        db.finish_attempt(att["id"], status="failed", error="failed")
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'cancelled' WHERE pk = ?", (self.task.pk,))
        child_json = self.state_dir / "fake-hc" / f"{ready['address']}.json"
        deadline = time.monotonic() + 5.0
        while not child_json.with_suffix(".exit").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(worker.cleanup_applied_worker(self.task, att["id"]))

        # Capture root out right before close deletes it, or verify stop file / root close
        self.assertTrue(close_task_terminal(self.task, final_state="error", final_msg=f"Crash with {secret}"))
        self.assertIsNone(hc_get_terminal(self.hc_bin, root_addr))
        stop_file = task_terminal._task_terminal_dir(self.task) / "stop"
        if stop_file.is_file():
            self.assertNotIn(secret, stop_file.read_text(encoding="utf-8"))

    def test_worker_end_to_end_shortens_osc7501_paths_while_keeping_events_lossless(self):
        wt = str(self.task.worktree.resolve())
        outside_home = str(self.root / "fake-home")
        Path(outside_home).mkdir(parents=True, exist_ok=True)
        long_cmd = f"pytest {wt}/tests/test_end_to_end_path_shortening.py --config={outside_home}/cfg.toml -k tail_arg"
        fake_codex = self.root / f"fake-codex-paths-{time.time_ns()}"
        fake_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr-paths-1'}), flush=True)\n"
            f"print(json.dumps({{'type': 'item.started', 'item': {{'id': 'c1', 'type': 'command_execution', 'command': {long_cmd!r}}}}}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'id': 'c1', 'type': 'command_execution', 'exit_code': 0, 'aggregated_output': 'ok'}}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'ok'}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)
        att = db.insert_attempt(
            self.task.pk,
            stage="build",
            subkey="phase-2-repair-1",
            role="implementer",
            provider="codex",
            model="gpt-5.4",
            status="running",
            owner_pid=os.getpid(),
        )
        req = RunRequest(
            prompt="Run path test",
            cwd=self.task.worktree,
            model="gpt-5.4",
            binary_override=str(fake_codex),
            env={"HOME": outside_home},
        )
        res = asyncio.run(worker.run_worker(self.task, att, req, None))
        self.assertTrue(res.ok, res)
        wdir = worker.worker_result_path(self.task, att["id"]).parent
        events_raw = (wdir / "events.jsonl").read_text(encoding="utf-8")
        # events.jsonl stays completely lossless (raw full worktree & HOME paths preserved)
        self.assertIn(long_cmd, events_raw)

        ready = json.loads((wdir / "ready.json").read_text(encoding="utf-8"))
        child_term = hc_get_terminal(self.hc_bin, ready["address"])
        self.assertTrue(child_term["name"].startswith(f"phase-2-r1-a{att['id']}-"), child_term["name"])

        child_out = (self.state_dir / "fake-hc" / f"{ready['address']}.out").read_text(encoding="utf-8")
        osc_msgs = [rec.get("msg", "") for rec in _parse_osc7501_all(child_out)]
        self.assertIn(
            "shell: pytest ./tests/test_end_to_end_path_shortening.py --config=~/cfg.toml -k tail_arg",
            osc_msgs,
        )

    def test_round_machine_helpers_and_timeline_formatting(self):
        # 0 rounds -> 8 base stages, no active round
        st0 = {"stage": "build", "rounds": [], "review": {"cycles": []}}
        self.assertIsNone(active_round_number(st0))
        self.assertEqual(display_stage_for_state(st0), "build")
        self.assertEqual(
            display_stages_for_state(st0),
            ["clarify", "prototype", "plan", "build", "review", "judge", "human-gate", "finish"],
        )
        self.assertEqual(display_stage_label("round-1"), "Round 1")
        self.assertEqual(display_stage_label("build"), "build")

        # Legacy spec -> plan
        self.assertEqual(display_stage_for_state({"stage": "spec", "rounds": []}), "plan")

        # Round 1 open in build -> round-1
        rounds = [{"n": 1, "kind": "judge", "status": "in progress"}]
        st_b = {"stage": "build", "rounds": rounds, "review": {"cycles": [{"id": 1, "round": None}]}}
        self.assertEqual(active_round_number(st_b), 1)
        self.assertEqual(display_stage_for_state(st_b), "round-1")
        self.assertEqual(
            display_stages_for_state(st_b),
            ["clarify", "prototype", "plan", "build", "round-1", "review", "judge", "human-gate", "finish"],
        )

        # Round 1 in review & judge (Cycle 2 explicit round=1 and legacy fallback omitting round key)
        cycles_explicit = [{"id": 1, "round": None}, {"id": 2, "round": 1}]
        cycles_legacy = [{"id": 1}, {"id": 2}]
        self.assertIsNone(cycle_round_number({"id": 2, "round": None}, rounds))
        self.assertEqual(cycle_round_number({"id": 2, "round": 1}, rounds), 1)
        self.assertEqual(cycle_round_number({"id": 2}, rounds), 1)
        for cycles in (cycles_explicit, cycles_legacy):
            for stage_name in ("review", "judge"):
                st_rj = {"stage": stage_name, "rounds": [{"n": 1, "status": "done"}], "review": {"cycles": cycles}}
                self.assertEqual(active_round_number(st_rj), 1)
                self.assertEqual(display_stage_for_state(st_rj), "round-1")
                self.assertEqual(
                    display_stages_for_state(st_rj),
                    ["clarify", "prototype", "plan", "build", "round-1", "review", "judge", "human-gate", "finish"],
                )

        # Multiple rounds (unsorted, duplicate, and invalid entries filtered) and human-gate
        st_multi = {
            "stage": "build",
            "rounds": [
                {"n": 2, "status": "open"},
                {"n": 1, "status": "done"},
                {"n": 1, "status": "done"},
                {"n": 0, "status": "done"},
                {"n": True, "status": "done"},
                {"n": "3", "status": "done"},
            ],
            "review": {"cycles": cycles_explicit},
        }
        self.assertEqual(active_round_number(st_multi), 2)
        self.assertEqual(display_stage_for_state(st_multi), "round-2")
        self.assertEqual(
            display_stages_for_state(st_multi),
            ["clarify", "prototype", "plan", "build", "round-1", "round-2", "review", "judge", "human-gate", "finish"],
        )
        st_hg = {
            "stage": "human-gate",
            "rounds": [{"n": 1, "status": "done"}, {"n": 2, "status": "done"}],
            "review": {"cycles": cycles_explicit},
        }
        self.assertIsNone(active_round_number(st_hg))
        self.assertEqual(display_stage_for_state(st_hg), "human-gate")
        self.assertEqual(
            display_stages_for_state(st_hg),
            ["clarify", "prototype", "plan", "build", "round-1", "round-2", "review", "judge", "human-gate", "finish"],
        )

        # Attempt subkey round attribution (including -repair-1 suffixes)
        st_full = {
            "stage": "judge",
            "rounds": [{"n": 1, "status": "done"}, {"n": 2, "status": "open"}],
            "review": {"cycles": [{"id": 1, "round": None}, {"id": 2, "round": 1}]},
        }
        self.assertIsNone(attempt_round_number({"subkey": "phase-1"}, state=st_full))
        self.assertIsNone(attempt_round_number({"subkey": "review-c1"}, state=st_full))
        self.assertEqual(attempt_round_number({"subkey": "round-1"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "round-2-repair-1"}, state=st_full), 2)
        self.assertEqual(attempt_round_number({"subkey": "review-c2"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "review-cycle-2-repair-1"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "check-v1-2-1"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "fix-c2-1"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "verify-c2"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "judge-c2"}, state=st_full), 1)
        self.assertEqual(attempt_round_number({"subkey": "land-c2"}, state=st_full), 1)

        # Timeline event formatting renders Round N labels cleanly
        line_start, osc_st, osc_msg, _ = task_terminal.format_timeline_event(
            {"kind": "run.started", "stage": "build", "display_stage": "round-1", "round": 1, "at": "2026-12-18T10:00:00Z"},
        )
        self.assertIn("Run started (Round 1)", line_start)
        self.assertEqual(osc_st, "working")
        self.assertEqual(osc_msg, "Run started (Round 1)")
        for sub in ("build", "review", "judge"):
            line_sc, osc_st_sc, osc_msg_sc, _ = task_terminal.format_timeline_event(
                {
                    "kind": "stage.changed",
                    "stage": sub,
                    "display_stage": "round-1",
                    "round": 1,
                    "step": f"Round 1 ({sub})",
                    "at": "2026-12-18T10:01:00Z",
                },
            )
            self.assertIn(f"Stage: Round 1 ({sub})", line_sc)
            self.assertEqual(osc_st_sc, "working")
            self.assertEqual(osc_msg_sc, f"Stage: Round 1 ({sub})")
        line_fb, osc_st_fb, osc_msg_fb, _ = task_terminal.format_timeline_event(
            {"kind": "stage.changed", "stage": "review", "display_stage": "round-1", "at": "2026-12-18T10:02:00Z"},
        )
        self.assertIn("Stage: Round 1", line_fb)
        self.assertEqual(osc_st_fb, "working")
        self.assertEqual(osc_msg_fb, "Stage: Round 1")

    def test_round_worker_sets_root_stage_and_emits_round_timeline_fields(self):
        with db.mutate_task_state(self.task.pk) as st:
            st["stage"] = "build"
            st["rounds"] = [{"n": 1, "kind": "judge", "status": "in progress", "notes": []}]
            st["review"]["cycles"] = [{"id": 1, "round": None, "findings": [], "checks": [], "results": [], "fixes": []}]

        fake_codex = self.root / f"fake-codex-round-{time.time_ns()}"
        fake_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr-round-1'}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'round ok'}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 12, 'output_tokens': 6}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)
        att = db.insert_attempt(
            self.task.pk,
            stage="build",
            subkey="round-1",
            role="implementer",
            provider="codex",
            model="gpt-5.4",
            status="running",
            owner_pid=os.getpid(),
        )
        req = RunRequest(
            prompt="Run round 1",
            cwd=self.task.worktree,
            model="gpt-5.4",
            binary_override=str(fake_codex),
        )
        res = asyncio.run(worker.run_worker(self.task, att, req, None))
        self.assertTrue(res.ok, res)
        meta = json.loads(task_terminal_meta_path(self.task).read_text(encoding="utf-8"))
        spec = json.loads((task_terminal._task_terminal_dir(self.task) / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(spec.get("stage"), "Round 1")

        # Verify _finish_agent_attempt and timeline events carry display_stage="round-1" and round=1
        orch = TaskOrchestrator(owner_kind="cli")
        orch._finish_agent_attempt(self.task, att, res, status="done")
        append_task_timeline(
            self.task,
            {
                "kind": "stage.changed",
                "stage": "review",
                "display_stage": "round-1",
                "round": 1,
                "step": "Round 1 (review)",
                "msg": "Stage: Round 1 (review)",
            },
        )
        append_task_timeline(
            self.task,
            {
                "kind": "stage.changed",
                "stage": "judge",
                "display_stage": "round-1",
                "round": 1,
                "step": "Round 1 (judge)",
                "msg": "Stage: Round 1 (judge)",
            },
        )

        tl_lines = [
            json.loads(line)
            for line in task_timeline_path(self.task).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        wf = next(e for e in tl_lines if e.get("kind") == "worker.finished" and e.get("attempt_id") == att["id"])
        self.assertEqual(wf.get("stage"), "build")
        self.assertEqual(wf.get("display_stage"), "round-1")
        self.assertEqual(wf.get("round"), 1)
        sc_steps = [
            (e.get("step"), e.get("display_stage"), e.get("round"))
            for e in tl_lines
            if e.get("kind") == "stage.changed"
        ]
        self.assertIn(("Round 1 (review)", "round-1", 1), sc_steps)
        self.assertIn(("Round 1 (judge)", "round-1", 1), sc_steps)

        root_out_path = self.state_dir / "fake-hc" / f"{meta['address']}.out"
        deadline = time.monotonic() + 5.0
        root_out = ""
        while time.monotonic() < deadline:
            if root_out_path.exists():
                root_out = root_out_path.read_text(encoding="utf-8")
                if "Stage: Round 1 (judge)" in root_out:
                    break
            time.sleep(0.05)
        self.assertIn("(Round 1)", root_out)
        self.assertIn("Stage: Round 1 (review)", root_out)
        self.assertIn("Stage: Round 1 (judge)", root_out)
        root_osc_msgs = [rec.get("msg", "") for rec in _parse_osc7501_all(root_out)]
        self.assertIn("Stage: Round 1 (review)", root_osc_msgs)
        self.assertIn("Stage: Round 1 (judge)", root_osc_msgs)


if __name__ == "__main__":
    unittest.main()
