#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

sys.path.insert(0, str(Path("test/cli").resolve()))
from v9_helpers import REPO_ROOT, git_run, init_state_env, make_repo, run_cli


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


# 1. Bundled skills/runweld/SKILL.md validation (exists, valid YAML frontmatter, no retired words, no `runweld session`)
skill_path = REPO_ROOT / "skills" / "runweld" / "SKILL.md"
assert skill_path.is_file(), f"missing bundled skill: {skill_path}"
skill_text = skill_path.read_text(encoding="utf-8")

check_links = load_check_links()
front_findings: dict[str, list[str]] = {"FRONT": []}
check_links.check_frontmatter(skill_path, "runweld", front_findings)
assert front_findings["FRONT"] == [], f"invalid frontmatter in SKILL.md: {front_findings['FRONT']}"

retired_hits = [m.group(0) for m in check_links.RETIRED_WORD_RE.finditer(skill_text)]
assert not retired_hits, f"retired words found in SKILL.md: {retired_hits}"
assert "runweld session" not in skill_text.lower(), "SKILL.md must not reference removed `runweld session`"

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
    for name, tdir in expected_targets.items():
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

print("ok")
PY
