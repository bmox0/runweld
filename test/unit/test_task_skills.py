"""Behavioral unit tests for task skill discovery, run.toml contract, planner schema, and prompt formatting."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from runweld.core.skills import (
    MAX_SKILL_DESCRIPTION_CHARS,
    discover_skills,
    format_available_skills_block,
    format_task_skills_block,
    normalize_run_skills,
    resolve_requested_skills,
    run_skill_contract_problems,
    validate_run_skills,
)
from runweld.core.structured import (
    StructuredValidationError,
    format_output_schema,
    validate_planner_turn,
)
from runweld.errors import RunweldError
from runweld.state.store import format_task_run_toml, read_task_run_toml
from runweld.workflow.spec_plan import run_contract_problems


def _write_skill(root: Path, dirname: str, content: str) -> Path:
    skill_dir = root / dirname
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(content, encoding="utf-8")
    return skill_file.resolve()


def _base_run_cfg(**overrides: object) -> dict[str, object]:
    cfg: dict[str, object] = {
        "tiers": {
            "primary": {"provider": "claude", "model": "opus"},
            "secondary": {"provider": "codex", "model": "gpt-5"},
        },
        "executors": {},
        "checks": {"phase": [], "full": [], "required": [], "phases": {}, "rationale": {}},
        "requirements": {},
        "runtime": {"setup": "", "port": False, "data_dir": False, "workspace": "worktree", "env_files": []},
        "finish": {"how": "ff-only", "target": "main", "delete_backups": True, "delete_branch": True},
    }
    cfg.update(overrides)
    return cfg


class TestSkillDiscovery(unittest.TestCase):
    def test_project_precedence_deduplication_exclusion_and_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "repo"
            home = root / "home"
            worktree.mkdir()
            home.mkdir()

            # Project skills: .agents/skills beats .claude/skills and global for same name (case-insensitive)
            proj_agents_shared = _write_skill(
                worktree / ".agents" / "skills",
                "shared-skill",
                "---\nname: Shared-Skill\ndescription: Project agents version.\n---\n",
            )
            _write_skill(
                worktree / ".claude" / "skills",
                "shared-dup",
                "---\nname: shared-skill\ndescription: Duplicate in project claude.\n---\n",
            )
            proj_codex_alpha = _write_skill(
                worktree / ".codex" / "skills",
                "alpha-local",
                "---\nname: alpha-local\ndescription: Project codex skill.\n---\n",
            )
            # Excluded built-in runweld skill (project & global, mixed case)
            _write_skill(
                worktree / ".agents" / "skills",
                "runweld",
                "---\nname: Runweld\ndescription: Should be excluded.\n---\n",
            )
            _write_skill(
                home / ".claude" / "skills",
                "runweld-dir",
                "---\nname: runweld\ndescription: Global runweld excluded too.\n---\n",
            )

            # Global skills across all standard roots
            _write_skill(
                home / ".agents" / "skills",
                "shared-skill",
                "---\nname: shared-skill\ndescription: Global version loses to project.\n---\n",
            )
            global_agents_zeta = _write_skill(
                home / ".agents" / "skills",
                "zeta",
                "---\nname: Zeta\ndescription: From global agents.\n---\n",
            )
            _write_skill(
                home / ".codex" / "skills",
                "zeta-dup",
                "---\nname: zeta\ndescription: Loses to global agents.\n---\n",
            )
            global_codex_beta = _write_skill(
                home / ".codex" / "skills",
                "beta",
                "---\nname: beta\ndescription: From global codex.\n---\n",
            )
            global_claude = _write_skill(
                home / ".claude" / "skills",
                "gamma",
                "---\nname: gamma\ndescription: From global claude.\n---\n",
            )
            global_gemini = _write_skill(
                home / ".gemini" / "config" / "skills",
                "delta",
                "---\nname: delta\ndescription: From global gemini.\n---\n",
            )
            global_opencode = _write_skill(
                home / ".config" / "opencode" / "skills",
                "epsilon",
                "---\nname: epsilon\ndescription: From global opencode.\n---\n",
            )

            skills = discover_skills(worktree, home=home, use_env=False)
            self.assertEqual(
                [(s["scope"], s["name"], s["path"]) for s in skills],
                [
                    ("project", "alpha-local", str(proj_codex_alpha)),
                    ("project", "Shared-Skill", str(proj_agents_shared)),
                    ("global", "beta", str(global_codex_beta)),
                    ("global", "delta", str(global_gemini)),
                    ("global", "epsilon", str(global_opencode)),
                    ("global", "gamma", str(global_claude)),
                    ("global", "Zeta", str(global_agents_zeta)),
                ],
            )
            self.assertEqual(skills[1]["description"], "Project agents version.")

    def test_frontmatter_variants_fallback_truncation_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "repo"
            home = root / "home"
            agents_dir = worktree / ".agents" / "skills"
            agents_dir.mkdir(parents=True)
            home.mkdir()

            # Double-quoted scalar with escapes and colons
            _write_skill(
                agents_dir,
                "quoted-dq",
                '---\nname: "quoted-dq"\ndescription: "Handles \\"quoted\\" text: cleanly\\tnow"\n---\n',
            )
            # Single-quoted scalar with doubled quotes
            _write_skill(
                agents_dir,
                "quoted-sq",
                "---\nname: 'quoted-sq'\ndescription: 'It''s a single-quoted value.'\n---\n",
            )
            # Folded multiline scalar
            _write_skill(
                agents_dir,
                "folded",
                "---\nname: folded\ndescription: >-\n  First folded line\n  and second line.\n---\n",
            )
            # Literal multiline scalar
            _write_skill(
                agents_dir,
                "literal",
                "---\nname: literal\ndescription: |\n  Line one\n\n  Line two.\n---\n",
            )
            # Missing frontmatter name & description -> fallback to dir name & first prose line
            _write_skill(
                agents_dir,
                "fallback-dir",
                "---\nowner: team\n---\n\n# Heading To Skip\n\n---\n\nFirst prose line   with   spaces.\nSecond line.\n",
            )
            # No frontmatter at all + long description truncation
            long_body = "# Title\n\n" + ("word " * 80).strip() + "\n"
            _write_skill(agents_dir, "long-desc", long_body)

            # Symlinked skill directory + broken symlink + unrelated plain file
            external_target = root / "external-skill"
            ext_file = _write_skill(
                root,
                "external-skill",
                "---\nname: linked-skill\ndescription: Loaded via symlink.\n---\n",
            )
            os.symlink(external_target, agents_dir / "linked-dir")
            os.symlink(root / "does-not-exist", agents_dir / "broken-link")
            (agents_dir / "README.md").write_text("Not a skill directory\n", encoding="utf-8")

            skills = discover_skills(worktree, home=home, use_env=False)
            by_name = {s["name"]: s for s in skills}

            self.assertEqual(by_name["quoted-dq"]["description"], 'Handles "quoted" text: cleanly now')
            self.assertEqual(by_name["quoted-sq"]["description"], "It's a single-quoted value.")
            self.assertEqual(by_name["folded"]["description"], "First folded line and second line.")
            self.assertEqual(by_name["literal"]["description"], "Line one Line two.")
            self.assertEqual(by_name["fallback-dir"]["description"], "First prose line with spaces.")
            self.assertEqual(by_name["linked-skill"]["path"], str(ext_file))
            self.assertEqual(by_name["linked-skill"]["description"], "Loaded via symlink.")

            truncated = by_name["long-desc"]["description"]
            self.assertLessEqual(len(truncated), MAX_SKILL_DESCRIPTION_CHARS)
            self.assertTrue(truncated.endswith("…"))

    def test_codex_home_env_respected_only_when_use_env_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            custom_codex = root / "custom-codex"
            home.mkdir()
            custom_skill = _write_skill(
                custom_codex / "skills",
                "env-skill",
                "---\nname: env-skill\ndescription: From CODEX_HOME.\n---\n",
            )
            default_skill = _write_skill(
                home / ".codex" / "skills",
                "default-skill",
                "---\nname: default-skill\ndescription: From home .codex.\n---\n",
            )

            prev = os.environ.get("CODEX_HOME")
            os.environ["CODEX_HOME"] = str(custom_codex)
            try:
                with_env = discover_skills(None, home=home, use_env=True)
                without_env = discover_skills(None, home=home, use_env=False)
            finally:
                if prev is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = prev

            self.assertEqual([s["path"] for s in with_env], [str(custom_skill)])
            self.assertEqual([s["path"] for s in without_env], [str(default_skill)])


class TestRunTomlSkillsContract(unittest.TestCase):
    def test_round_trip_with_and_without_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            skill_a = _write_skill(
                tdir / "skills",
                "alpha",
                "---\nname: alpha\ndescription: Alpha skill.\n---\n",
            )
            skill_b = _write_skill(
                tdir / "skills",
                "beta",
                "---\nname: beta\ndescription: Beta skill.\n---\n",
            )

            # Empty skills omitted in TOML and normalized to []
            cfg_empty = _base_run_cfg()
            toml_empty = format_task_run_toml(cfg_empty)
            self.assertNotIn("[[skills]]", toml_empty)
            (tdir / "run.toml").write_text(toml_empty, encoding="utf-8")
            loaded_empty, _ = read_task_run_toml(tdir)
            self.assertEqual(loaded_empty["skills"], [])

            # Populated skills round-trip cleanly
            cfg_with_skills = _base_run_cfg(
                skills=[
                    {
                        "name": "alpha",
                        "scope": "project",
                        "path": str(skill_a),
                        "description": "Use   for   alpha\nphase.",
                    },
                    {
                        "name": "beta",
                        "scope": "global",
                        "path": str(skill_b),
                    },
                ]
            )
            toml_text = format_task_run_toml(cfg_with_skills)
            self.assertIn("[[skills]]", toml_text)
            (tdir / "run.toml").write_text(toml_text, encoding="utf-8")
            loaded, _ = read_task_run_toml(tdir)
            self.assertEqual(
                loaded["skills"],
                [
                    {
                        "name": "alpha",
                        "scope": "project",
                        "path": str(skill_a),
                        "description": "Use for alpha phase.",
                    },
                    {
                        "name": "beta",
                        "scope": "global",
                        "path": str(skill_b),
                        "description": "",
                    },
                ],
            )
            self.assertEqual(run_skill_contract_problems(loaded["skills"]), [])

    def test_invalid_skills_entries_rejected_and_missing_paths_reported(self) -> None:
        self.assertEqual(validate_run_skills(None), [])
        self.assertEqual(validate_run_skills([]), [])
        self.assertTrue(validate_run_skills("not-a-list"))
        self.assertTrue(validate_run_skills(["not-a-table"]))

        problems = validate_run_skills(
            [
                {"name": "ok", "scope": "project", "path": "/tmp/a/SKILL.md"},
                {"name": "OK", "scope": "bad-scope", "path": "line1\nline2", "description": 123},
                {"name": "   ", "scope": "global", "path": ""},
            ]
        )
        joined = "\n".join(problems)
        self.assertIn("duplicate skill name", joined)
        self.assertIn("scope", joined)
        self.assertIn("path", joined)
        self.assertIn("description", joined)
        self.assertIn("name", joined)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            bad_toml = (
                format_task_run_toml(_base_run_cfg())
                + '\n[[skills]]\nname = "bad"\nscope = "invalid"\npath = "/tmp/x/SKILL.md"\n'
            )
            (tdir / "run.toml").write_text(bad_toml, encoding="utf-8")
            with self.assertRaises(RunweldError) as ctx:
                read_task_run_toml(tdir)
            self.assertEqual(ctx.exception.code, "bad-run-config")

            # Missing path on disk fails run_skill_contract_problems and run_contract_problems
            missing_path = str(tdir / "nonexistent" / "SKILL.md")
            skill_entries = [
                {"name": "ghost", "scope": "project", "path": missing_path, "description": "Missing file"}
            ]
            contract_probs = run_skill_contract_problems(skill_entries)
            self.assertEqual(len(contract_probs), 1)
            self.assertIn("ghost", contract_probs[0])
            self.assertIn(missing_path, contract_probs[0])

            run_cfg = {**_base_run_cfg(), "skills": skill_entries}
            workflow_probs = run_contract_problems(tdir, {"project_requirements": {}, "run": {}, "plan": {}}, run_cfg, None)
            self.assertTrue(any("ghost" in p for p in workflow_probs))

    def test_resolve_requested_skills_and_normalize_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_one = _write_skill(root, "one", "---\nname: Vue-Dev\ndescription: Vue.\n---\n")
            p_two = _write_skill(root, "two", "---\nname: iOS-PWA\ndescription: iOS.\n---\n")
            available = [
                {"name": "Vue-Dev", "scope": "project", "path": str(p_one), "description": "Vue."},
                {"name": "iOS-PWA", "scope": "global", "path": str(p_two), "description": "iOS."},
            ]

            resolved = resolve_requested_skills(
                ["ios-pwa", "unknown-skill", str(p_one), "IOS-PWA", "vue-dev"],
                available,
            )
            self.assertEqual([s["name"] for s in resolved], ["iOS-PWA", "Vue-Dev"])
            self.assertEqual(resolve_requested_skills(None, available), [])
            self.assertEqual(normalize_run_skills(None), [])


class TestPlannerPrototyperSkillsSchema(unittest.TestCase):
    def test_validate_planner_turn_prototyper_skills(self) -> None:
        # Omitted skills leaves the prototyper payload backward-compatible (no extra key)
        parsed_default = validate_planner_turn(
            {
                "reply": "Spawning prototype.",
                "action": "spawn_prototyper",
                "prototyper": {"brief": "Build interactive preview", "kind": "ui"},
            },
            stage="prototype",
        )
        self.assertEqual(parsed_default["prototyper"].get("skills", []), [])
        self.assertNotIn("skills", parsed_default["prototyper"])

        # Valid skills list trimmed and preserved
        parsed_with = validate_planner_turn(
            {
                "reply": "Spawning prototype with design skill.",
                "action": "spawn_prototyper",
                "prototyper": {
                    "brief": "Build interactive preview",
                    "kind": "ui",
                    "artifact_name": "preview.html",
                    "skills": ["  design-taste-frontend ", "storyboard"],
                },
            },
            stage="prototype",
        )
        self.assertEqual(
            parsed_with["prototyper"]["skills"],
            ["design-taste-frontend", "storyboard"],
        )

        # Invalid prototyper.skills values rejected
        for bad_skills in ("not-a-list", [""], ["line1\nline2"], [42]):
            with self.assertRaises(StructuredValidationError) as ctx:
                validate_planner_turn(
                    {
                        "reply": "Spawning prototype.",
                        "action": "spawn_prototyper",
                        "prototyper": {"brief": "Preview", "skills": bad_skills},
                    },
                    stage="prototype",
                )
            self.assertIn("prototyper.skills", str(ctx.exception))

        schema_doc = format_output_schema("planner_turn", stage="prototype")
        self.assertIn('"skills": ["skill-name"]', schema_doc)


class TestSkillPromptFormatting(unittest.TestCase):
    def test_format_available_skills_block_per_stage(self) -> None:
        self.assertEqual(format_available_skills_block([], stage="clarify"), "")
        self.assertEqual(format_available_skills_block([], stage="plan"), "")

        catalog = [
            {
                "name": "behavioral-testing",
                "scope": "global",
                "path": "/skills/behavioral-testing/SKILL.md",
                "description": "Test observable contracts.",
            },
            {
                "name": "no-desc",
                "scope": "project",
                "path": "/repo/.agents/skills/no-desc/SKILL.md",
                "description": "",
            },
        ]

        clarify_block = format_available_skills_block(catalog, stage="clarify")
        self.assertIn("## Available Skills (freshly discovered)", clarify_block)
        self.assertIn(
            "- `behavioral-testing` (global) — Test observable contracts. (`/skills/behavioral-testing/SKILL.md`)",
            clarify_block,
        )
        self.assertIn(
            "- `no-desc` (project) (`/repo/.agents/skills/no-desc/SKILL.md`)",
            clarify_block,
        )
        self.assertIn("prototyper.skills", clarify_block)

        proto_block = format_available_skills_block(catalog, stage="prototype")
        self.assertIn("prototyper.skills", proto_block)

        plan_block = format_available_skills_block(catalog, stage="plan")
        self.assertIn("## Available Skills (freshly discovered)", plan_block)
        self.assertIn("[[skills]]", plan_block)
        self.assertIn("run.toml", plan_block)
        self.assertNotIn("prototyper.skills", plan_block)

    def test_format_task_skills_block_per_role(self) -> None:
        self.assertEqual(format_task_skills_block([], role="implementer"), "")
        self.assertEqual(format_task_skills_block(None, role="reviewer"), "")

        skills = [
            {
                "name": "vue-development",
                "scope": "global",
                "path": "/skills/vue-development/SKILL.md",
                "description": "Vue 3 Composition API patterns.",
            }
        ]

        expected_phrases = {
            "prototyper": "prototype before writing the artifact",
            "implementer": "progressive disclosure",
            "reviewer": "producible written source",
            "verifier": "verify the runtime or Done cases",
            "judge": "weighing findings",
        }
        for role, phrase in expected_phrases.items():
            block = format_task_skills_block(skills, role=role)
            self.assertIn("## Task Skills", block, msg=f"missing heading for {role}")
            self.assertIn(phrase, block, msg=f"missing role guidance for {role}")
            self.assertIn(
                "- `vue-development` (global) — Vue 3 Composition API patterns. (`/skills/vue-development/SKILL.md`)",
                block,
            )


if __name__ == "__main__":
    unittest.main()
