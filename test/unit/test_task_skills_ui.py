"""Behavioral tests for task skills exposure in the UI snapshot and dashboard."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from cli_helpers import make_repo, onboard_repo, run_cli
from runweld.state.store import mutate_state, resolve_task_ref
from runweld.ui.server import DASHBOARD_HTML_PATH
from runweld.ui.snapshot import build_global_snapshot


def _find_task(payload: dict, task_id: str) -> dict:
    for proj in payload.get("projects") or []:
        for task in proj.get("tasks") or []:
            if task.get("id") == task_id:
                return task
    raise AssertionError(f"task {task_id!r} not found in snapshot")


class TestTaskSkillsUi(unittest.TestCase):
    def test_snapshot_exposes_empty_draft_and_frozen_skills(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runweld-task-skills-ui-") as tmp:
            root = Path(tmp).resolve()
            state_dir = root / "state"
            env_patch = {
                "RUNWELD_STATE_DIR": str(state_dir),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            with mock.patch.dict(os.environ, env_patch):
                repo = make_repo(root, "repo")
                onboard_repo(repo, factory_name="personal", slug="demo", state_dir=state_dir)
                run_cli(
                    ["task", "start", "sk-ui", "--goal", "Show task skills in dashboard", "--project", "personal/demo"],
                    cwd=repo,
                    state_dir=state_dir,
                    check=True,
                )

                # 1. Default empty skills from a newly started task
                snap_empty, etag_empty = build_global_snapshot()
                task_empty = _find_task(snap_empty, "sk-ui")
                self.assertEqual(task_empty["skills"], [])
                self.assertEqual(task_empty["run_source"], "draft")

                # 2. Live [[skills]] entries in draft run.toml show up immediately and update ETag
                tref = resolve_task_ref(factory_name="personal", project_slug="demo", task_id="sk-ui")
                run_toml_path = tref.task_dir / "run.toml"
                base_run_toml = run_toml_path.read_text(encoding="utf-8")
                project_skill_path = str(repo / ".agents" / "skills" / "project-checks" / "SKILL.md")
                global_skill_path = "/Users/example/.agents/skills/behavioral-testing/SKILL.md"
                draft_skills = [
                    {
                        "name": "project-checks",
                        "scope": "project",
                        "path": project_skill_path,
                        "description": "Repository-specific verification workflow",
                    },
                    {
                        "name": "behavioral-testing",
                        "scope": "global",
                        "path": global_skill_path,
                        "description": "Test observable contracts",
                    },
                ]
                run_toml_path.write_text(
                    base_run_toml
                    + "\n[[skills]]\n"
                    + 'name = "project-checks"\n'
                    + 'scope = "project"\n'
                    + f'path = "{project_skill_path}"\n'
                    + 'description = "Repository-specific verification workflow"\n'
                    + "\n[[skills]]\n"
                    + 'name = "behavioral-testing"\n'
                    + 'scope = "global"\n'
                    + f'path = "{global_skill_path}"\n'
                    + 'description = "Test observable contracts"\n',
                    encoding="utf-8",
                )

                snap_draft, etag_draft = build_global_snapshot()
                task_draft = _find_task(snap_draft, "sk-ui")
                self.assertEqual(task_draft["skills"], draft_skills)
                self.assertEqual(task_draft["run_source"], "draft")
                self.assertFalse(task_draft["run_drifted"])
                self.assertNotEqual(etag_draft, etag_empty)

                # 3. After plan approval, snapshot exposes frozen st["run"]["skills"] even if run.toml drifts
                frozen_skills = [draft_skills[0]]
                with mutate_state(tref) as st:
                    st["stage"] = "finish"
                    st["status"] = "completed"
                    st.setdefault("plan", {})["approved"] = {
                        "by": "Alice",
                        "words": "approved",
                        "at": "2026-01-01T00:00:00Z",
                    }
                    st["run"]["skills"] = list(frozen_skills)

                snap_frozen, _ = build_global_snapshot()
                task_frozen = _find_task(snap_frozen, "sk-ui")
                self.assertEqual(task_frozen["run_source"], "approved")
                self.assertEqual(task_frozen["stage"], "finish")
                self.assertTrue(task_frozen["run_drifted"])
                self.assertEqual(task_frozen["skills"], frozen_skills)

    def test_dashboard_html_renders_skills_and_has_valid_js(self) -> None:
        self.assertTrue(DASHBOARD_HTML_PATH.is_file(), f"missing dashboard at {DASHBOARD_HTML_PATH}")
        html = DASHBOARD_HTML_PATH.read_text(encoding="utf-8")

        # 1. Runtime & Finish section renders Skills row (empty fallback + tag list with path tooltip)
        runtime_idx = html.index("<!-- 6. Runtime & Finish -->")
        acceptance_idx = html.index("<!-- 7. Acceptance Criteria -->")
        runtime_section = html[runtime_idx:acceptance_idx]
        self.assertIn("setting.skills && setting.skills.length", runtime_section)
        self.assertIn("skillTooltip(sk, true)", runtime_section)

        # 2. Mobile Finish Run Statistics section renders skills strip
        mobile_stats_idx = html.index('<div class="stream-head"><h2 class="stream-title">Run Statistics</h2></div>')
        legacy_finish_idx = html.index("<!-- Legacy Finish View")
        mobile_stats_section = html[mobile_stats_idx:legacy_finish_idx]
        self.assertIn('v-if="taskSkills.length"', mobile_stats_section)
        self.assertIn("fr-skills-strip", mobile_stats_section)
        self.assertIn("skillTooltip(sk)", mobile_stats_section)

        # 3. Shared Run Statistics Card (Build, Review, Judge, Round N, Human Gate) renders skills strip
        shared_stats_idx = html.index("<!-- Shared Run Statistics Card (Build, Review, Judge, Round N, Human Gate) -->")
        finish_rail_idx = html.index("<!-- Finish Right Rail: Integration Outcome + Run Statistics -->")
        shared_stats_section = html[shared_stats_idx:finish_rail_idx]
        self.assertIn('v-if="taskSkills.length"', shared_stats_section)
        self.assertIn("fr-skills-strip", shared_stats_section)
        self.assertIn("skillTooltip(sk)", shared_stats_section)

        # 4. Finish Right Rail Run Statistics card renders skills strip
        drawer_idx = html.index("<!-- Right-Docked Task Drawer")
        finish_rail_section = html[finish_rail_idx:drawer_idx]
        self.assertIn('v-if="taskSkills.length"', finish_rail_section)
        self.assertIn("fr-skills-strip", finish_rail_section)
        self.assertIn("skillTooltip(sk)", finish_rail_section)

        # 5. Computed properties & setup() export
        self.assertIn("const taskSkills = computed(", html)
        self.assertIn("label: 'Skills'", html)
        self.assertIn("'None configured'", html)
        setup_return = html[html.rindex("return {") :]
        self.assertIn("taskSkills", setup_return)
        self.assertIn("skillTooltip", setup_return)

        # 6. Inline <script> blocks pass node --check syntax validation
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.DOTALL)
        inline_scripts = [s for s in scripts if s.strip()]
        self.assertTrue(inline_scripts, "expected inline scripts in dashboard.html")
        with tempfile.TemporaryDirectory(prefix="runweld-dash-js-") as tmp:
            for idx, body in enumerate(inline_scripts):
                js_path = Path(tmp) / f"dashboard-script-{idx}.js"
                js_path.write_text(body, encoding="utf-8")
                proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, f"JS syntax error in script #{idx}:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
