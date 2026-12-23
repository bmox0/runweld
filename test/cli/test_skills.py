from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile
import unittest

from runweld.cli.parser import build_parser
from cli_helpers import REPO_ROOT, git_run, init_state_env, make_repo, run_cli


def load_check_links():
    spec = importlib.util.spec_from_file_location("check_links", REPO_ROOT / "scripts" / "check-links.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def targets_by_name(payload: dict) -> dict[str, dict]:
    raw = payload.get("targets")
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, list):
        out: dict[str, dict] = {}
        for item in raw:
            if isinstance(item, dict):
                key = str(item.get("name") or item.get("target") or item.get("id") or "")
                if key:
                    out[key] = item
        return out
    raise AssertionError(f"Expected 'targets' list or dict in skills JSON payload: {payload}")


class SkillsTest(unittest.TestCase):
    def test_skills(self) -> None:
        # 1. Bundled resources/skills/runweld/SKILL.md validation (exists, valid YAML frontmatter, no retired words, no `runweld session`)
        skill_path = REPO_ROOT / "resources" / "skills" / "runweld" / "SKILL.md"
        assert skill_path.is_file(), f"missing bundled skill: {skill_path}"
        skill_text = skill_path.read_text(encoding="utf-8")

        check_links = load_check_links()
        front_findings: dict[str, list[str]] = {"FRONT": []}
        check_links.check_frontmatter(skill_path, "runweld", front_findings)
        assert front_findings["FRONT"] == [], f"invalid frontmatter in SKILL.md: {front_findings['FRONT']}"

        retired_hits = [m.group(0) for m in check_links.RETIRED_WORD_RE.finditer(skill_text)]
        assert not retired_hits, f"retired words found in SKILL.md: {retired_hits}"
        assert "runweld session" not in skill_text.lower(), "SKILL.md must not reference removed `runweld session`"

        # 1b. Every CLI invocation in SKILL.md code spans / fenced blocks must resolve against the live parser
        parser = build_parser()
        checked_cmds: set[str] = set()
        body = skill_text.split("---", 2)[2]
        code_segments = re.findall(r"```[^\n]*\n(.*?)```", body, flags=re.S) + re.findall(r"`([^`\n]+)`", body)
        for seg in code_segments:
            for line in seg.splitlines():
                for m in re.finditer(r"(?<![/$A-Za-z0-9_.-])runweld\s+([a-z][a-z0-9-]*(?:\s+[a-z][a-z0-9-]*){0,3})", line):
                    tokens = m.group(1).split()
                    cur = parser
                    matched: list[str] = []
                    for tok in tokens:
                        submap = getattr(cur, "subcommand_map", {}) or {}
                        if tok in submap:
                            matched.append(tok)
                            cur = submap[tok]
                        else:
                            assert matched, f"Unknown top-level runweld command in SKILL.md: {m.group(0)!r}"
                            # If the parent parser still requires a subcommand, verify tok is an argument/special help token rather than a typo
                            if submap and matched[0] != "help" and not tok.startswith("-"):
                                # Commands like `runweld ui`, `runweld review verify browser help` accept optional subcommands/args
                                if matched not in (["ui"], ["review", "verify", "browser"]):
                                    raise AssertionError(
                                        f"Unknown subcommand {tok!r} in SKILL.md command {m.group(0)!r} (valid: {sorted(submap)})"
                                    )
                            break
                    checked_cmds.add(" ".join(["runweld", *matched]))
        assert len(checked_cmds) >= 35, f"Expected broad CLI command coverage in SKILL.md, got {len(checked_cmds)}: {sorted(checked_cmds)}"

        # 1c. `runweld help agents` reflects orchestration & diagnostic updates
        agents_help = run_cli(["help", "agents"], cwd=REPO_ROOT, check=True).stdout
        for needle in ("$runweld", "last_activity_at", "active_workers", "dashboard_url", "needs_inspection", "execution_summary", "contract_problems", "--steps-json"):
            assert needle in agents_help, f"Missing {needle!r} in `runweld help agents`"

        run_guide = run_cli(["help", "guide", "run-file"], cwd=REPO_ROOT, check=True).stdout
        for section in ("[checks.phases]", "[requirements]", "contract_problems"):
            assert section in run_guide, f"Missing {section!r} in the bundled run file guide"
        assert '[verification."N"]' not in run_guide, "Removed [verification.\"N\"] section must not appear in the bundled run file guide"

        # Setup examples must use live command flags [run#executor-profiles-and-roles].
        help_examples = parser.format_help().split("Examples:\n", 1)[1]
        for line in help_examples.splitlines():
            command = shlex.split(line.strip())
            if command[1:3] in (["factory", "init"], ["profile", "add"], ["project", "onboard"]):
                _, unknown = parser.parse_known_args(command[1:])
                assert not unknown, f"unsupported options in {line.strip()}: {unknown}"

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            sdir = init_state_env(tmp)
            tmp_home = tmp / "home"
            tmp_home.mkdir()
            repo = make_repo(tmp, "target-repo")

            expected_targets = {
                "agents": tmp_home / ".agents" / "skills" / "runweld",
                "codex": tmp_home / ".codex" / "skills" / "runweld",
                "claude": tmp_home / ".claude" / "skills" / "runweld",
                "agy": tmp_home / ".gemini" / "config" / "skills" / "runweld",
                "opencode": tmp_home / ".config" / "opencode" / "skills" / "runweld",
            }

            # 2. Initial `runweld skills status` -> all 5 targets report installed: False
            st0_raw = json.loads(
                run_cli(["skills", "status", "--home", str(tmp_home), "--json"], cwd=tmp, state_dir=sdir, check=True).stdout
            )
            st0 = targets_by_name(st0_raw)
            assert set(st0.keys()) == set(expected_targets.keys()), st0
            for name in expected_targets:
                assert st0[name]["installed"] is False, (name, st0[name])

            # 3. `runweld skills install --target auto` with .codex and .gemini pre-created -> installs agents, codex, agy ONLY
            (tmp_home / ".codex").mkdir(parents=True, exist_ok=True)
            (tmp_home / ".gemini").mkdir(parents=True, exist_ok=True)
            auto_out = json.loads(
                run_cli(["skills", "install", "--target", "auto", "--home", str(tmp_home), "--json"], cwd=tmp, state_dir=sdir, check=True).stdout
            )
            assert auto_out, auto_out

            for name in ("agents", "codex", "agy"):
                tdir = expected_targets[name]
                assert (tdir / "SKILL.md").is_file(), f"missing {tdir / 'SKILL.md'}"
                assert (tdir / ".runweld-skill.json").is_file(), f"missing {tdir / '.runweld-skill.json'}"
                assert (tdir / "SKILL.md").read_text(encoding="utf-8") == skill_text
                meta = json.loads((tdir / ".runweld-skill.json").read_text(encoding="utf-8"))
                assert isinstance(meta, dict) and meta, meta
            for name in ("claude", "opencode"):
                assert not (expected_targets[name] / "SKILL.md").exists(), f"unexpected auto install for {name}"

            st_auto = targets_by_name(
                json.loads(run_cli(["skills", "status", "--home", str(tmp_home), "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
            )
            for name in ("agents", "codex", "agy"):
                assert st_auto[name]["installed"] is True and st_auto[name]["up_to_date"] is True, (name, st_auto[name])
            for name in ("claude", "opencode"):
                assert st_auto[name]["installed"] is False, (name, st_auto[name])

            # 4. `runweld skills install --target all` from inside a Git repo -> all 5 global paths installed, ZERO files in repo
            all_out = json.loads(
                run_cli(["skills", "install", "--target", "all", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert all_out, all_out
            assert git_run(["status", "--porcelain"], cwd=repo) == "", "skills install must write ZERO files into target Git repo"
            for _name, tdir in expected_targets.items():
                assert (tdir / "SKILL.md").is_file(), f"missing {tdir / 'SKILL.md'}"
                assert (tdir / ".runweld-skill.json").is_file(), f"missing {tdir / '.runweld-skill.json'}"
                assert (tdir / "SKILL.md").read_text(encoding="utf-8") == skill_text

            # 5. Status reports all 5 installed & up_to_date; tampering flips up_to_date to False; re-install repairs it
            st_all = targets_by_name(
                json.loads(run_cli(["skills", "status", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            )
            for name in expected_targets:
                assert st_all[name]["installed"] is True and st_all[name]["up_to_date"] is True, (name, st_all[name])

            agy_skill = expected_targets["agy"] / "SKILL.md"
            agy_skill.write_text(skill_text + "\n<!-- tampered -->\n", encoding="utf-8")
            st_dirty = targets_by_name(
                json.loads(run_cli(["skills", "status", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            )
            assert st_dirty["agy"]["installed"] is True and st_dirty["agy"]["up_to_date"] is False, st_dirty["agy"]
            for name in ("agents", "codex", "claude", "opencode"):
                assert st_dirty[name]["installed"] is True and st_dirty[name]["up_to_date"] is True, (name, st_dirty[name])

            run_cli(["skills", "install", "--target", "agy", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True)
            st_fixed = targets_by_name(
                json.loads(run_cli(["skills", "status", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            )
            assert st_fixed["agy"]["installed"] is True and st_fixed["agy"]["up_to_date"] is True, st_fixed["agy"]
            assert agy_skill.read_text(encoding="utf-8") == skill_text

            # 5b. `runweld skills install` actively checks `hc` (OK / STOPPED / MISSING) in both JSON and text output
            hc_ok_json = json.loads(
                run_cli(["skills", "install", "--target", "agy", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert hc_ok_json["herdr"]["available"] is True and hc_ok_json["herdr"]["server_running"] is True, hc_ok_json["herdr"]
            hc_ok_txt = run_cli(["skills", "install", "--target", "agy", "--home", str(tmp_home)], cwd=repo, state_dir=sdir, check=True).stdout
            assert "herdr-core (hc): OK" in hc_ok_txt, hc_ok_txt

            hc_stopped_txt = run_cli(
                ["skills", "install", "--target", "agy", "--home", str(tmp_home)],
                cwd=repo,
                env={"RUNWELD_TEST_HC_OFFLINE": "1"},
                state_dir=sdir,
                check=True,
            ).stdout
            assert "herdr-core (hc): STOPPED" in hc_stopped_txt, hc_stopped_txt

            hc_missing_env = {"RUNWELD_HC_BIN": str(tmp / "no-such-hc")}
            hc_missing_json = json.loads(
                run_cli(["skills", "install", "--target", "agy", "--home", str(tmp_home), "--json"], cwd=repo, env=hc_missing_env, state_dir=sdir, check=True).stdout
            )
            assert hc_missing_json["herdr"]["available"] is False, hc_missing_json["herdr"]
            hc_missing_txt = run_cli(
                ["skills", "install", "--target", "agy", "--home", str(tmp_home)],
                cwd=repo,
                env=hc_missing_env,
                state_dir=sdir,
                check=True,
            ).stdout
            assert "herdr-core (hc): MISSING" in hc_missing_txt and "https://herdr.dev/core/" in hc_missing_txt, hc_missing_txt

            # 6. `runweld skills uninstall --target all` cleans up all 5 targets cleanly
            un_out = json.loads(
                run_cli(["skills", "uninstall", "--target", "all", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout
            )
            assert un_out, un_out
            for name, tdir in expected_targets.items():
                assert not (tdir / "SKILL.md").exists(), f"{name} SKILL.md was not removed"
                assert not (tdir / ".runweld-skill.json").exists(), f"{name} .runweld-skill.json was not removed"

            st_end = targets_by_name(
                json.loads(run_cli(["skills", "status", "--home", str(tmp_home), "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            )
            for name in expected_targets:
                assert st_end[name]["installed"] is False, (name, st_end[name])

            # 7. `runweld tools models codex --json` & unknown provider error handling (`bogus` -> exit 1 + `unknown-provider`)
            fake_bin = tmp / "fake-bin"
            fake_bin.mkdir()
            fake_codex = fake_bin / "codex"
            fake_codex.write_text("#!/usr/bin/env python3\nimport sys\nprint('codex 0.175.0')\n", encoding="utf-8")
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            codex_home = tmp / "codex-home"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")
            (codex_home / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-5.4",
                                "display_name": "GPT-5.4",
                                "visibility": "list",
                                "default_reasoning_level": "high",
                                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            models_env = {
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "CODEX_HOME": str(codex_home),
            }

            cdx_models = json.loads(
                run_cli(["tools", "models", "codex", "--json"], cwd=tmp, env=models_env, state_dir=sdir, check=True).stdout
            )
            assert cdx_models["ok"] is True and cdx_models["provider"] == "codex", cdx_models
            assert cdx_models["default_model"] == "gpt-5.4", cdx_models
            assert any(m["id"] == "gpt-5.4" and "high" in m.get("efforts", []) for m in cdx_models["models"]), cdx_models

            cdx_refresh = json.loads(
                run_cli(["tools", "models", "codex", "--refresh", "--json"], cwd=tmp, env=models_env, state_dir=sdir, check=True).stdout
            )
            assert cdx_refresh["ok"] is True and cdx_refresh["provider"] == "codex", cdx_refresh

            bad_provider = run_cli(["tools", "models", "bogus", "--json"], cwd=tmp, env=models_env, state_dir=sdir)
            assert bad_provider.returncode == 1, (bad_provider.returncode, bad_provider.stdout, bad_provider.stderr)
            assert "unknown-provider" in (bad_provider.stderr + bad_provider.stdout), (bad_provider.stdout, bad_provider.stderr)


if __name__ == "__main__":
    unittest.main()
