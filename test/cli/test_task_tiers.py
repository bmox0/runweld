import json
from pathlib import Path
import tempfile
import tomllib
import unittest

from runweld.state import db
from runweld.state.schema import NAMED_AGENT_ROLES, resolve_role_executor
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from cli_helpers import (
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


class TaskTiersTests(unittest.TestCase):
    def test_task_model_tiers_and_preview(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            fdir = onboard_repo(repo, state_dir=sdir)
            pcfg = fdir / "projects" / repo.name / "project.toml"

            def cli(*args, cwd=repo):
                return run_cli(list(args), cwd=cwd, state_dir=sdir, check=True).stdout

            def data(*args, cwd=repo):
                return json.loads(cli(*args, "--json", cwd=cwd))

            def fails(code, *args, cwd=repo):
                result = run_cli(list(args), cwd=cwd, state_dir=sdir)
                assert result.returncode and code in result.stderr, result.stderr

            def start(task, *args):
                return data("task", "start", task, "--goal", "Choose model assignments", *args)

            def assignments(payload):
                return {(row["role"], row.get("scope")): row for row in payload["assignments"]}

            cli("profile", "add", "preset", "--factory", "work",
                "--primary", "preset-planner", "--primary-provider", "codex", "--primary-effort", "high",
                "--secondary", "preset-secondary", "--secondary-provider", "codex", "--secondary-effort", "high")
            cli("profile", "add", "other", "--factory", "work",
                "--primary", "other-primary", "--primary-provider", "other-provider",
                "--secondary", "other-secondary", "--secondary-provider", "other-provider")
            with pcfg.open("a") as f:
                f.write('\n[executors.judge]\nmodel = "project-judge"\n'
                        '\n[executors.lander]\nprovider = "other-provider"\nmodel = "project-land"\n'
                        'effort = "medium"\n')

            start("ordinary", "--profile", "preset")
            ordinary = data("task", "executors", "ordinary")
            assert ordinary["roles"]["judge"]["model"] == "project-judge", ordinary
            assert ordinary["roles"]["planner"]["model"] == "preset-planner", ordinary
            assert ordinary["roles"]["reviewer"]["model"] == "preset-planner", ordinary
            assert assignments(ordinary)[("reviewer", "delta")]["model"] == "preset-secondary", ordinary
            assert set(ordinary["roles"]) == set(NAMED_AGENT_ROLES)

            tref = resolve_task_ref(cwd=repo, task_id="ordinary")
            with mutate_state(tref) as state:
                state["status"] = "completed"
                state["run"].pop("tiers")
                state["run"]["executors"] = {
                    "primary": {"provider": "codex", "model": "historic-primary"},
                    "secondary": {"provider": "codex", "model": "historic-secondary"},
                }
            fails("bad-run-config", "task", "executors", "ordinary")

            models = ("--primary", "primary-model", "--secondary", "secondary-model")
            pair = (*models, "--primary-provider", "codex", "--secondary-provider", "codex")
            fails("provider", "task", "start", "bad", "--goal", "Missing provider", *models)
            fcfg = fdir / "factory.toml"
            original_factory, original_project = fcfg.read_text(), pcfg.read_text()
            fcfg.write_text('name = "work"\n')
            pcfg.write_text("\n".join(line for line in original_project.splitlines() if not line.startswith("profile = ")))
            no_default = start("no-default", *pair)
            no_default_file = Path(no_default["run_file"])
            assert set(tomllib.loads(no_default_file.read_text())["executors"]) == {"judge", "lander"}
            for role in ("judge", "lander"):
                cli("task", "config", "reset", "no-default", "--role", role)
            assert "executors" not in tomllib.loads(no_default_file.read_text())
            plain = data("task", "executors", "no-default")
            assert "effort" not in plain["roles"]["reviewer"]
            assert {key for key, row in assignments(plain).items() if row["model"] == "primary-model"} == {
                ("planner", None), ("judge", None), ("reviewer", "full"),
            }
            assert {key for key, row in assignments(plain).items() if row["model"] == "secondary-model"} == {
                ("scout", None), ("prototyper", None), ("implementer", None), ("verifier", None),
                ("lander", None), ("reporter", None), ("reviewer", "delta"),
            }
            assert not any(row["override"] for row in plain["assignments"])
            no_default_tree = Path(no_default["worktree"])
            cli("task", "setup", "--preview", cwd=no_default_tree)
            cli("profile", "add", "standalone", "--factory", "work",
                "--primary", "profile-base", "--primary-provider", "codex",
                "--secondary", "profile-small", "--secondary-provider", "codex")
            cli("profile", "use", "standalone", "no-default")
            assert data("task", "config", "check", cwd=no_default_tree)["ok"]
            assert data("task", "executors", cwd=no_default_tree)["roles"]["planner"]["model"] == "profile-base"
            complete_clarify(result="Update the sample app.", cwd=no_default_tree, state_dir=sdir)
            cli("profile", "use", "standalone", "no-default")
            cli("prototype", "skip", "--by", "Fixture", "--words", "skip", cwd=no_default_tree)
            fcfg.write_text(original_factory)
            pcfg.write_text(original_project)
            cli("profile", "use", "preset", "--project")

            for flags, error in [
                (("--primary", "one"), "--secondary"),
                (("--primary", "", "--secondary", "two"), "--primary"),
                ((*pair, "--profile", "preset"), "--profile"),
                ((*pair, "--model", "one"), "--model"),
                ((*pair, "--scout-provider", "other-provider"), "without setting model"),
                ((*pair, "--lander-provider", "codex"), "--lander-model"),
            ]:
                fails(error, "task", "start", "bad", "--goal", "Invalid tier input", *flags)
                assert not git_run(["branch", "--list", "runweld/bad"], cwd=repo)
                assert not list(sdir.glob("tasks/*/*/*-bad"))
                assert db.get_task(tref.project.id, "bad") is None

            first = start("tiered", *pair, "--primary-effort", "high", "--secondary-effort", "high",
                          "--reviewer-model", "secondary-model",
                          "--implementer-model", "task-impl", "--no-implementer-effort",
                          "--lander-effort", "low", "--judge-model", "task-judge")
            tree, tdir = Path(first["worktree"]), Path(first["task_dir"])
            run_file = Path(first["run_file"])
            raw = tomllib.loads(run_file.read_text())
            assert "profile" not in raw and set(raw["executors"]) == {"reviewer", "implementer", "judge", "lander"}, raw
            assert raw["tiers"] == {
                "primary": {"provider": "codex", "model": "primary-model", "effort": "high"},
                "secondary": {"provider": "codex", "model": "secondary-model", "effort": "high"},
            }, raw

            ex = data("task", "executors", cwd=tree)
            assert set(ex["roles"]) == set(NAMED_AGENT_ROLES)
            rows = assignments(ex)
            assert len(rows) == 10 and len(ex["assignments"]) == 10, ex
            assert {key for key, row in rows.items() if row["tier"] == "primary"} == {
                ("planner", None), ("judge", None), ("reviewer", "full"),
            }, rows
            assert rows[("reviewer", "full")]["override"] and rows[("reviewer", "delta")]["override"]
            assert ex["roles"]["reviewer"]["model"] == "secondary-model"
            assert rows[("implementer", None)]["model"] == "task-impl" and "effort" not in rows[("implementer", None)]
            assert ex["roles"]["judge"]["model"] == "task-judge"
            assert ex["roles"]["lander"] == {"provider": "other-provider", "model": "project-land", "effort": "low"}
            assert cli("task", "executors", cwd=tree).count("· override") == 5
            assert "Reviewer Full [Primary] — secondary-model (high) · override" in cli("task", "config", "show", cwd=tree)
            assert assignments(data("task", "config", "check", cwd=tree)) == rows
            assert resolve_role_executor(raw, "reviewer", reviewer_scope="delta")["model"] == "secondary-model"

            complete_clarify(result="Update the sample app.", cwd=tree, state_dir=sdir)
            cli("prototype", "skip", "--by", "Fixture", "--words", "skip", cwd=tree)
            (tdir / "plan.md").write_text("# Tier preview [run#tier-preview]\n\n## Phases\n\n### Phase 1: Example\n"
                                         "Territory: src/app.py\nWaits: none\n\n## Done\n\n1. App works — you check\n")
            (tdir / "summary.md").write_text("Exercise task executor selection.\n")
            run_file.write_text(run_file.read_text() + '\n[run]\nfixture = "keep"\n"build.mode" = "fast"\n'
                                'options = { "cache.size" = 1.25 }\n')
            write_run_contract(run_file.parent, phase_checks={1: ["test -f src/app.py"]})
            cli("plan", "compile", cwd=tree)
            candidate = data("plan", "review", cwd=tree)
            assert assignments(candidate) == rows
            assert "Reviewer Delta [Secondary] — secondary-model (high) · override" in cli("plan", "review", cwd=tree)
            approve = ("plan", "approve", "--by", "Fixture", "--words", "approved", "--revision")
            valid_draft = run_file.read_text()
            tiered_ref = resolve_task_ref(cwd=tree)
            draft_state = load_state(tiered_ref)
            # The existing workspace and environment file copies come from task start. [run#workspace-isolation]
            for field, value in (("workspace", '"branch"'), ("env_files", '[".env"]')):
                changed_workspace = valid_draft.replace("[runtime]\n", f"[runtime]\n{field} = {value}\n")
                run_file.write_text(changed_workspace)
                for command in (("task", "config", "check"), ("plan", "review"), (*approve, candidate["revision"])):
                    fails(f"[runtime].{field} is fixed at task start", *command, cwd=tree)
                readiness = data("next", cwd=tree)["context"]
                assert readiness["plan_ready_for_approval"] is False and readiness["plan_revision"] is None, readiness
                assert run_file.read_text() == changed_workspace and load_state(tiered_ref) == draft_state
            for field in ("modle", "full.model"):
                invalid_draft = valid_draft.replace(
                    '[executors.reviewer]\nmodel = "secondary-model"', f'[executors.reviewer]\n{field} = "pinned"',
                )
                assert invalid_draft != valid_draft
                run_file.write_text(invalid_draft)
                error = f"unknown executor field executors.reviewer.{field.split('.')[0]}"
                for command in (
                    ("task", "executors"), ("task", "config", "check"), ("plan", "review"),
                    (*approve, candidate["revision"]), ("task", "config", "reset", "--role", "implementer"),
                ):
                    fails(error, *command, cwd=tree)
                    assert run_file.read_text() == invalid_draft
                    assert load_state(tiered_ref) == draft_state
            run_file.write_text(valid_draft)
            run_file.write_text(run_file.read_text().replace('model = "primary-model"', 'model = "changed-primary"'))
            fails("review-stale", *approve, candidate["revision"], cwd=tree)
            run_file.write_text(run_file.read_text().replace('model = "changed-primary"', 'model = "secondary-model"'))
            equal_override = data("plan", "review", cwd=tree)
            assert all(assignments(equal_override)[("reviewer", scope)]["override"] for scope in ("full", "delta"))
            assert tomllib.loads(run_file.read_text())["executors"]["implementer"]["effort"] is False
            cli("task", "config", "reset", "tiered", "--role", "reviewer", cwd=tree)
            assert tomllib.loads(run_file.read_text())["run"] == {
                "fixture": "keep", "build.mode": "fast", "options": {"cache.size": 1.25},
            }
            assert data("plan", "review", cwd=tree)["roles"] == equal_override["roles"]
            fails("review-stale", *approve, equal_override["revision"], cwd=tree)
            run_file.write_text(run_file.read_text()
                                .replace('model = "secondary-model"', 'model = "changed-primary"', 1)
                                .replace('model = "secondary-model"', 'model = "changed-secondary"'))
            candidate = data("plan", "review", cwd=tree)
            rows = assignments(candidate)
            assert rows[("reviewer", "full")]["model"] == "changed-primary" and not rows[("reviewer", "full")]["override"]
            assert rows[("reviewer", "delta")]["model"] == "changed-secondary" and not rows[("reviewer", "delta")]["override"]
            assert rows[("implementer", None)]["override"] and "effort" not in rows[("implementer", None)]
            assert candidate["roles"]["reviewer"]["model"] == "changed-primary"

            # Setup follows explicit draft work and reuses it only for matching approved inputs. [planning#progressive-run-settings]
            setup = ("task", "setup")
            empty = data(*setup, cwd=tree)
            assert empty["setup_command"] is None and empty["port"] and empty["data_dir"], empty
            exclude = Path(git_run(["rev-parse", "--path-format=absolute", "--git-path", "info/exclude"], cwd=tree))
            with exclude.open("a") as f:
                f.write('\nsetup-one\nsetup-two\n')
            first_setup = 'echo first >> setup-one'
            revised_setup = 'test -z "$RUNWELD_PORT$RUNWELD_DATA_DIR" && echo revised >> setup-two'
            run_file.write_text(run_file.read_text().replace('setup = ""', f"setup = {json.dumps(first_setup)}"))
            preview = data(*setup, "--preview", cwd=tree)
            assert preview["setup_command"] == first_setup and not preview["already_done"], preview
            assert not (tree / "setup-one").exists()
            data(*setup, cwd=tree)
            data(*setup, cwd=tree)
            assert (tree / "setup-one").read_text() == "first\n"
            run_file.write_text(run_file.read_text().replace(json.dumps(first_setup), json.dumps(revised_setup))
                                .replace("port = true", "port = false").replace("data_dir = true", "data_dir = false"))
            candidate = data("plan", "review", cwd=tree)
            assert candidate["runtime"]["setup"] == revised_setup
            satisfy_baseline(cwd=tree, state_dir=sdir)
            approved = data(*approve, candidate["revision"], cwd=tree)
            preview = data(*setup, "--preview", cwd=tree)
            assert preview["setup_command"] == revised_setup and not preview["already_done"], preview
            assert preview["port"] is None and preview["data_dir"] is None, preview
            assert not (tree / "setup-two").exists()
            cli("build", "phase", "start", "1", cwd=tree)
            data(*setup, cwd=tree)
            assert (tree / "setup-two").read_text() == "revised\n"
            assert load_state(tiered_ref)["alloc"]["setup_files"] == ["setup-one", "setup-two"]
            frozen_run = run_file.read_text()
            snapshot = Path(approved["snapshot_dir"]) / "run.toml"
            assert snapshot.read_text() == frozen_run
            cli("profile", "use", "other", "--project")
            run_file.write_text(frozen_run.replace('provider = "codex"', 'provider = "new-provider"'))
            edited = run_file.read_text()
            with mutate_state(tiered_ref) as state:
                state["stage"] = "spec"
            fails("frozen", "task", "config", "reset", "tiered", "--role", "reviewer", cwd=tree)
            fails("frozen", "profile", "use", "other", "tiered", cwd=tree)
            with mutate_state(tiered_ref) as state:
                state["stage"] = "build"
            ex = data("task", "executors", cwd=tree)
            assert ex["drifted"] and "(approved)" in ex["source"] and assignments(ex) == rows
            assert assignments(data("plan", "review", cwd=tree))[("reviewer", "full")]["provider"] == "new-provider"
            assert run_file.read_text() == edited and snapshot.read_text() == frozen_run

            cli("profile", "use", "preset", "--project")
            switched = start("switched", *models, "--primary-provider", "other-provider", "--secondary-provider", "other-provider",
                             "--implementer-model", "task-impl", "--reviewer-model", "task-reviewer")
            switched_cfg = data("task", "config", "show", "switched")["config"]
            assert switched_cfg["tiers"]["primary"] == {"provider": "other-provider", "model": "primary-model"}
            switched_ref = resolve_task_ref(cwd=repo, task_id="switched")
            with mutate_state(switched_ref) as state:
                state["stage"] = "spec"
            assert data("task", "config", "reset", "switched", "--role", "reviewer")["reset"]
            cli("profile", "use", "other", "switched")
            assert load_state(switched_ref)["stage"] == "spec"
            switched_run = Path(switched["run_file"])
            raw = tomllib.loads(switched_run.read_text())
            assert raw["profile"] == "other" and raw["tiers"]["secondary"]["model"] == "other-secondary"
            assert data("task", "executors", "switched")["roles"]["implementer"]["model"] == "task-impl"
            assert data("task", "config", "reset", "switched", "--role", "implementer")["reset"]
            assert data("task", "executors", "switched")["roles"]["implementer"]["model"] == "other-secondary"

            no_default_file.write_text(no_default_file.read_text() + '\n[executors.secondary]\nmodel = "legacy"\n')
            fails("unknown executor role 'secondary'", "task", "config", "check", "no-default")


if __name__ == "__main__":
    unittest.main()
