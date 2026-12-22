"""Unit tests for the Claude Code autonomous CLI runner (`ClaudeRunner`)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import runweld.runners as runners_pkg
from runweld.runners import DEFAULT_REGISTRY, ClaudeRunner, RunEvent, RunRequest, test_runner_connection
from runweld.runners.claude import (
    READ_ONLY_DISALLOWED_TOOLS,
    ClaudeStreamParser,
    claude_args,
    claude_subprocess_env,
)


def _write_fake_claude(directory: Path, body: str) -> Path:
    path = directory / "claude"
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


class ClaudeRegistryTests(unittest.TestCase):
    def test_default_registry_resolves_claude_and_alias(self) -> None:
        self.assertIn("ClaudeRunner", runners_pkg.__all__)
        self.assertIn("claude", DEFAULT_REGISTRY.list_names())
        runner = DEFAULT_REGISTRY.get("claude")
        alias_runner = DEFAULT_REGISTRY.get("claude-code")
        self.assertIsInstance(runner, ClaudeRunner)
        self.assertIs(runner, alias_runner)
        self.assertEqual(DEFAULT_REGISTRY.normalize("claude-code"), "claude")
        self.assertEqual(DEFAULT_REGISTRY.normalize("CLAUDE-CODE"), "claude")
        described = {d["name"]: d for d in DEFAULT_REGISTRY.describe_all()}
        self.assertIn("claude", described)
        self.assertEqual(described["claude"]["binary"], "claude")
        self.assertTrue(described["claude"]["supports_resume"])
        self.assertTrue(described["claude"]["supports_readonly"])
        self.assertEqual(described["claude"]["efforts"], ["low", "medium", "high", "xhigh", "max"])

    def test_capabilities_and_effort_validation(self) -> None:
        runner = ClaudeRunner()
        self.assertEqual(runner.name, "claude")
        self.assertEqual(runner.binary, "claude")
        self.assertTrue(runner.capabilities.supports_resume)
        self.assertTrue(runner.capabilities.supports_readonly)
        for level in ("low", "medium", "high", "xhigh", "max"):
            self.assertEqual(runner.effort_for(level), level)
            self.assertEqual(runner.effort_for(level.upper()), level)
        self.assertIsNone(runner.effort_for("unknown"))
        self.assertIsNone(runner.effort_for(None))
        self.assertIsNone(runner.effort_for(""))


class ClaudeArgsAndEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cwd = Path("/tmp/demo-repo")

    def test_default_workspace_write_mode(self) -> None:
        req = RunRequest(prompt="fix bug", cwd=self.cwd)
        argv = claude_args(req)
        self.assertEqual(argv[:4], ["-p", "--output-format", "stream-json", "--verbose"])
        self.assertIn("--permission-mode", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("--no-session-persistence", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--resume", argv)

    def test_read_only_mode(self) -> None:
        req = RunRequest(prompt="inspect", cwd=self.cwd, read_only=True)
        argv = claude_args(req)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        disallowed = argv[argv.index("--disallowedTools") + 1].split(",")
        self.assertIn("Read", allowed)
        self.assertIn("Glob", allowed)
        self.assertIn("Grep", allowed)
        self.assertEqual(tuple(disallowed), READ_ONLY_DISALLOWED_TOOLS)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_full_access_mode(self) -> None:
        req = RunRequest(prompt="implement", cwd=self.cwd, full_access=True)
        argv = claude_args(req)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--permission-mode", argv)

    def test_no_tools_mode_blocks_tools_dirs_resume_and_persistence(self) -> None:
        req = RunRequest(
            prompt="summarize",
            cwd=self.cwd,
            no_tools=True,
            full_access=True,
            persist_session=True,
            resume_session="sess-ignored",
            add_dirs=["/tmp/extra"],
        )
        argv = claude_args(req)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--resume", argv)
        self.assertNotIn("--add-dir", argv)

    def test_persist_session_model_effort_system_prompt_and_add_dirs(self) -> None:
        req = RunRequest(
            prompt="hello",
            cwd=self.cwd,
            system_prompt="Be concise.",
            model="claude-opus-4-6",
            effort="high",
            persist_session=True,
            add_dirs=["/tmp/dir-a", "/tmp/dir-b"],
        )
        argv = claude_args(req, effort="high")
        self.assertNotIn("--no-session-persistence", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-4-6")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "Be concise.")
        add_dir_values = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--add-dir"]
        self.assertEqual(add_dir_values, ["/tmp/dir-a", "/tmp/dir-b"])

    def test_resume_session_omits_no_persistence_and_system_prompt(self) -> None:
        req = RunRequest(
            prompt="continue",
            cwd=self.cwd,
            system_prompt="Initial system prompt",
            resume_session="sess-42",
            persist_session=False,
        )
        argv = claude_args(req)
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-42")
        self.assertNotIn("--no-session-persistence", argv)
        self.assertNotIn("--append-system-prompt", argv)

    def test_subprocess_env_strips_claudecode_and_herdr(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"CLAUDECODE": "1", "HERDR_TOKEN": "secret", "KEEP_ME": "yes"},
            clear=False,
        ):
            env = claude_subprocess_env({"CLAUDECODE": "nested", "EXTRA_VAR": "ok"})
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("HERDR_TOKEN", env)
        self.assertEqual(env["KEEP_ME"], "yes")
        self.assertEqual(env["EXTRA_VAR"], "ok")


class ClaudeStreamParserTests(unittest.TestCase):
    def test_full_multiturn_stream_json_parsing(self) -> None:
        parser = ClaudeStreamParser()
        events: list[RunEvent] = []
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "sess-101"}),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "sess-101",
                    "message": {
                        "id": "msg_1",
                        "content": [
                            {"type": "thinking", "thinking": "Inspecting src/app.py"},
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "Read",
                                "input": {"file_path": "src/app.py"},
                            },
                        ],
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 50,
                            "cache_read_input_tokens": 200,
                            "output_tokens": 25,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "session_id": "sess-101",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_1",
                                "content": [{"type": "text", "text": "VALUE = 1"}],
                                "is_error": False,
                            }
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "sess-101",
                    "message": {
                        "id": "msg_2",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_2",
                                "name": "Bash",
                                "input": {"command": "pytest -q\necho done"},
                            }
                        ],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_2",
                                "content": "command failed",
                                "is_error": True,
                            }
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "sess-101",
                    "message": {
                        "id": "msg_3",
                        "content": [{"type": "text", "text": "All checks inspected."}],
                        "usage": {
                            "input_tokens": 120,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 300,
                            "output_tokens": 40,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "All checks inspected.",
                    "session_id": "sess-101",
                    "total_cost_usd": 0.0125,
                    "usage": {
                        "input_tokens": 220,
                        "cache_creation_input_tokens": 50,
                        "cache_read_input_tokens": 500,
                        "output_tokens": 65,
                    },
                }
            ),
        ]
        for line in lines:
            events.extend(parser.feed_line(line))

        self.assertEqual(parser.session_id, "sess-101")
        self.assertEqual([e.text for e in events if e.kind == "session"], ["sess-101"])
        self.assertEqual([e.text for e in events if e.kind == "thinking"], ["Inspecting src/app.py"])
        tool_events = [e for e in events if e.kind == "tool"]
        self.assertEqual(len(tool_events), 2)
        self.assertEqual(tool_events[0].tool_id, "toolu_1")
        self.assertEqual(tool_events[0].text, "Read: src/app.py")
        self.assertEqual(tool_events[1].text, "Bash: pytest -q")

        tr_events = [e for e in events if e.kind == "tool_result"]
        self.assertEqual(len(tr_events), 2)
        self.assertTrue(tr_events[0].ok)
        self.assertEqual(tr_events[0].text, "VALUE = 1")
        self.assertFalse(tr_events[1].ok)
        self.assertEqual(tr_events[1].text, "command failed")

        self.assertEqual(parser.final_text, "All checks inspected.")
        self.assertEqual(parser.usage.input_tokens, 770)
        self.assertEqual(parser.usage.output_tokens, 65)
        self.assertEqual(parser.usage.cached_tokens, 500)
        self.assertAlmostEqual(parser.cost_usd or 0.0, 0.0125)
        usage_events = [e for e in events if e.kind == "usage"]
        self.assertEqual(usage_events[-1].data["cost_usd"], 0.0125)
        self.assertFalse(parser.result_is_error)
        self.assertEqual(parser.errors, [])

    def test_partial_stream_deltas_do_not_duplicate_assistant_text(self) -> None:
        parser = ClaudeStreamParser()
        events: list[RunEvent] = []
        for payload in (
            {"type": "stream_event", "event": {"type": "message_start"}},
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Step 1"}},
            },
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}},
            },
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}},
            },
            {
                "type": "assistant",
                "message": {
                    "id": "msg_stream",
                    "content": [
                        {"type": "thinking", "thinking": "Step 1"},
                        {"type": "text", "text": "Hello world"},
                    ],
                },
            },
        ):
            events.extend(parser.feed_line(json.dumps(payload)))

        text_events = [e for e in events if e.kind == "text"]
        self.assertEqual([(e.text, e.delta) for e in text_events], [("Hello ", True), ("world", True)])
        thinking_events = [e for e in events if e.kind == "thinking"]
        self.assertEqual([(e.text, e.delta) for e in thinking_events], [("Step 1", True)])
        self.assertEqual(parser.final_text, "Hello world")

    def test_error_results_and_malformed_lines(self) -> None:
        parser = ClaudeStreamParser()
        ev1 = parser.feed_line("not valid json warning line")
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0].kind, "status")
        self.assertEqual(ev1[0].text, "not valid json warning line")

        ev2 = parser.feed_line(json.dumps({"type": "error", "error": {"message": "rate limited"}}))
        self.assertEqual(ev2[0].kind, "error")
        self.assertEqual(ev2[0].text, "rate limited")

        ev3 = parser.feed_line(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "error_max_turns",
                    "is_error": True,
                    "errors": ["Reached max turns"],
                    "modelUsage": {
                        "claude-sonnet-4-6": {
                            "inputTokens": 50,
                            "cacheReadInputTokens": 20,
                            "cacheCreationInputTokens": 10,
                            "outputTokens": 15,
                        }
                    },
                }
            )
        )
        self.assertTrue(parser.result_is_error)
        self.assertIn("Reached max turns", parser.errors)
        self.assertEqual(parser.usage.input_tokens, 80)
        self.assertEqual(parser.usage.output_tokens, 15)
        self.assertEqual(parser.usage.cached_tokens, 20)
        self.assertTrue(any(e.kind == "error" and e.text == "Reached max turns" for e in ev3))

    def test_message_id_usage_deduplication_and_result_only_text(self) -> None:
        parser = ClaudeStreamParser()
        # Same message.id emitted twice (e.g. separate content blocks) must not double-count usage
        parser.feed_line(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_dup",
                        "content": [{"type": "thinking", "thinking": "t"}],
                        "usage": {"input_tokens": 50, "output_tokens": 10},
                    },
                }
            )
        )
        parser.feed_line(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_dup",
                        "content": [{"type": "tool_use", "id": "t1", "name": "LS", "input": {"path": "."}}],
                        "usage": {"input_tokens": 50, "output_tokens": 20},
                    },
                }
            )
        )
        self.assertEqual(parser.usage.input_tokens, 50)
        self.assertEqual(parser.usage.output_tokens, 20)

        # Result-only stream emits text event cleanly
        p2 = ClaudeStreamParser()
        evs = p2.feed_line(
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK"})
        )
        self.assertEqual(p2.final_text, "OK")
        self.assertTrue(any(e.kind == "text" and e.text == "OK" for e in evs))


FAKE_CLAUDE_SCRIPT = r'''
import json, os, sys, time

if "--version" in sys.argv:
    print("2.1.283 (Claude Code)")
    sys.exit(0)

prompt = sys.stdin.read()

if "SLEEP_FOREVER" in prompt:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-sleep"}), flush=True)
    time.sleep(30)
    sys.exit(0)

if "FAIL_NONZERO" in prompt:
    sys.stderr.write("authentication failed\n")
    sys.stderr.flush()
    sys.exit(2)

if "FAIL_RESULT_ERROR" in prompt:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-err"}), flush=True)
    print(
        json.dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "Budget exceeded",
                "session_id": "sess-err",
            }
        ),
        flush=True,
    )
    sys.exit(0)

assert "CLAUDECODE" not in os.environ, f"CLAUDECODE leaked: {os.environ.get('CLAUDECODE')}"
assert "-p" in sys.argv and "--output-format" in sys.argv and "stream-json" in sys.argv and "--verbose" in sys.argv

resume_id = sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else ""
session_id = resume_id or "sess-fresh-77"
print(json.dumps({"type": "system", "subtype": "init", "session_id": session_id}), flush=True)
print("non-json diagnostic line", flush=True)
print(
    json.dumps(
        {
            "type": "assistant",
            "session_id": session_id,
            "message": {
                "id": "m1",
                "content": [
                    {"type": "tool_use", "id": "tu1", "name": "Grep", "input": {"pattern": "ClaudeRunner"}},
                ],
            },
        }
    ),
    flush=True,
)
print(
    json.dumps(
        {
            "type": "user",
            "session_id": session_id,
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu1", "content": "src/runweld/runners/claude.py", "is_error": False}
                ]
            },
        }
    ),
    flush=True,
)
reply = json.dumps({"prompt": prompt, "argv": sys.argv[1:], "session_id": session_id})
print(
    json.dumps(
        {
            "type": "assistant",
            "session_id": session_id,
            "message": {
                "id": "m2",
                "content": [{"type": "text", "text": reply}],
            },
        }
    ),
    flush=True,
)
print(
    json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": reply,
            "session_id": session_id,
            "total_cost_usd": 0.003,
            "usage": {
                "input_tokens": 90,
                "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 40,
                "output_tokens": 30,
            },
        }
    ),
    flush=True,
)
'''


class ClaudeRunnerSubprocessTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_and_list_models(self) -> None:
        runner = ClaudeRunner()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = _write_fake_claude(tmp, FAKE_CLAUDE_SCRIPT)

            probe = await runner.probe(binary_override=str(fake_bin))
            self.assertTrue(probe.available)
            self.assertEqual(probe.version, "2.1.283")
            self.assertEqual(probe.path, str(fake_bin))

            missing_probe = await runner.probe(binary_override=str(tmp / "nonexistent-claude"))
            self.assertFalse(missing_probe.available)

            cfg_dir = tmp / "claude-cfg"
            cfg_dir.mkdir()
            (cfg_dir / "settings.json").write_text(json.dumps({"model": "claude-custom-5"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(cfg_dir), "ANTHROPIC_MODEL": ""}, clear=False):
                listed = await runner.list_models(binary_override=str(fake_bin))
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["provider"], "claude")
            self.assertEqual(listed["source"], "settings.json")
            self.assertEqual(listed["default_model"], "claude-custom-5")
            self.assertEqual(listed["models"][0]["id"], "claude-custom-5")

            missing_models = await runner.list_models(binary_override=str(tmp / "nonexistent-claude"))
            self.assertFalse(missing_models["ok"])

    async def test_run_streaming_resume_and_env_stripping(self) -> None:
        runner = ClaudeRunner()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = _write_fake_claude(tmp, FAKE_CLAUDE_SCRIPT)
            events: list[RunEvent] = []
            spawned: list[tuple[int, int]] = []

            with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}, clear=False):
                res = await runner.run(
                    RunRequest(
                        prompt="inspect runner",
                        cwd=tmp,
                        model="claude-sonnet-4-6",
                        effort="high",
                        read_only=True,
                        persist_session=True,
                        add_dirs=[str(tmp)],
                        binary_override=str(fake_bin),
                        on_spawn=lambda pid, pgid: spawned.append((pid, pgid)),
                    ),
                    on_event=events.append,
                )

            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.session_id, "sess-fresh-77")
            self.assertEqual(res.usage.input_tokens, 140)
            self.assertEqual(res.usage.output_tokens, 30)
            self.assertEqual(res.usage.cached_tokens, 40)
            self.assertEqual(len(spawned), 1)
            self.assertGreater(spawned[0][0], 0)

            kinds = [e.kind for e in events]
            self.assertIn("session", kinds)
            self.assertIn("status", kinds)
            self.assertIn("tool", kinds)
            self.assertIn("tool_result", kinds)
            self.assertIn("text", kinds)
            self.assertIn("usage", kinds)

            payload = json.loads(res.text)
            self.assertEqual(payload["prompt"], "inspect runner")
            self.assertIn("--permission-mode", payload["argv"])
            self.assertNotIn("--no-session-persistence", payload["argv"])

            resumed = await runner.run(
                RunRequest(
                    prompt="follow up",
                    cwd=tmp,
                    resume_session=res.session_id,
                    full_access=True,
                    binary_override=str(fake_bin),
                )
            )
            self.assertTrue(resumed.ok, resumed.error)
            self.assertEqual(resumed.session_id, "sess-fresh-77")
            resumed_payload = json.loads(resumed.text)
            self.assertIn("--resume", resumed_payload["argv"])
            self.assertIn("--dangerously-skip-permissions", resumed_payload["argv"])

    async def test_run_errors_cancellation_timeout_and_missing_binary(self) -> None:
        runner = ClaudeRunner()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = _write_fake_claude(tmp, FAKE_CLAUDE_SCRIPT)

            # Non-zero exit code
            err_res = await runner.run(
                RunRequest(prompt="FAIL_NONZERO", cwd=tmp, binary_override=str(fake_bin))
            )
            self.assertFalse(err_res.ok)
            self.assertEqual(err_res.exit_code, 2)
            self.assertIn("authentication failed", err_res.error)

            # Zero exit code but stream-json result has is_error=true
            res_err = await runner.run(
                RunRequest(prompt="FAIL_RESULT_ERROR", cwd=tmp, binary_override=str(fake_bin))
            )
            self.assertFalse(res_err.ok)
            self.assertEqual(res_err.session_id, "sess-err")
            self.assertIn("Budget exceeded", res_err.error)

            # Cancellation
            cancel = asyncio.Event()

            async def trigger_cancel() -> None:
                await asyncio.sleep(0.15)
                cancel.set()

            cancel_task = asyncio.create_task(trigger_cancel())
            try:
                stopped_res = await runner.run(
                    RunRequest(
                        prompt="SLEEP_FOREVER",
                        cwd=tmp,
                        timeout_seconds=10.0,
                        cancel_event=cancel,
                        binary_override=str(fake_bin),
                    )
                )
            finally:
                await cancel_task
            self.assertFalse(stopped_res.ok)
            self.assertTrue(stopped_res.stopped)
            self.assertEqual(stopped_res.error, "Stopped")

            # Timeout
            timeout_res = await runner.run(
                RunRequest(
                    prompt="SLEEP_FOREVER",
                    cwd=tmp,
                    timeout_seconds=0.2,
                    binary_override=str(fake_bin),
                )
            )
            self.assertFalse(timeout_res.ok)
            self.assertTrue(timeout_res.timed_out)
            self.assertIn("timed out", timeout_res.error)

            # Missing binary
            missing_res = await runner.run(
                RunRequest(prompt="hi", cwd=tmp, binary_override=str(tmp / "no-such-claude"))
            )
            self.assertFalse(missing_res.ok)
            self.assertIn("not found in PATH", missing_res.error)

    async def test_connection_helper_accepts_claude_and_alias(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = _write_fake_claude(tmp, FAKE_CLAUDE_SCRIPT)
            res = await test_runner_connection(
                "claude-code",
                model="sonnet",
                effort="low",
                cwd=tmp,
                binary_override=str(fake_bin),
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["provider"], "claude")
            self.assertEqual(res["model"], "sonnet")
            self.assertEqual(res["effort"], "low")
            self.assertIsNone(res["error"])


if __name__ == "__main__":
    unittest.main()
