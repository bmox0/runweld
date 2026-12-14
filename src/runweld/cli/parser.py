"""Parser for base commands and the nine workflow stages."""

from __future__ import annotations

import argparse
from typing import Any

from runweld import __version__
from runweld.cli.commands import base, build_review, discovery, factory, judge_finish, runtime_ops, skills, spec_plan
from runweld.cli.help import TreeParser, cmd_help
from runweld.engine.next_router import cmd_next
from runweld.ui.server import cmd_ui
from runweld.state.schema import (
    EXECUTOR_ROLES,
    FINDING_KINDS,
    FINISH_MODES,
    NOTE_CAUSES,
    VERIFY_OUTCOMES,
    WORKSPACE_MODES,
)


def _add_json(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON")


def _add_project_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-f", "--factory", help="factory name (disambiguates project slug)")
    p.add_argument("-p", "--project", help="project slug or <factory>/<slug> (auto-detected from cwd)")


def _add_opt_id(p: argparse.ArgumentParser) -> None:
    p.add_argument("id", nargs="?", metavar="TASK_ID", help="task ID (or <project>/<task_id>; auto-detected in worktree)")
    _add_project_flags(p)


def _add_executor_flags(p: argparse.ArgumentParser) -> None:
    for role in EXECUTOR_ROLES:
        p.add_argument(f"--{role}-provider", help=f"{role} executor provider name")
        p.add_argument(f"--{role}-model", help=f"{role} executor model name")
        g = p.add_mutually_exclusive_group()
        g.add_argument(f"--{role}-effort", help=f"optional {role} effort level")
        g.add_argument(f"--no-{role}-effort", action="store_true", help=f"clear {role} effort")


class _ScopeOptionAction(argparse.Action):
    """Allow `-f/--factory` and `-p/--project` as either value selectors or bare scope flags."""

    def __init__(self, option_strings: list[str], dest: str, *, flag_dest: str, **kwargs: Any) -> None:
        self.flag_dest = flag_dest
        kwargs["nargs"] = "?"
        kwargs.setdefault("default", None)
        super().__init__(option_strings, dest, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if values is None:
            setattr(namespace, self.flag_dest, True)
        else:
            setattr(namespace, self.dest, values)


def build_parser() -> TreeParser:
    root = TreeParser(prog="runweld")
    root.add_argument("--version", action="version", version=f"runweld {__version__}", help="show CLI version")
    top = root.add_subparsers(dest="l1", metavar="COMMAND", required=True)

    # =========================================================================
    # Base commands
    # =========================================================================

    # 1. help
    p_help = top.add_parser("help", help="show help, guides (`help guide`), roles (`help role`), or `help agents`")
    p_help.add_argument("path", nargs="*", metavar="PATH", help="command path, `agents`, `guide <topic>`, or `role <name>`")
    p_help.set_defaults(handler=lambda a: cmd_help(root, a))

    # 2. factory {root|init|clone|add|list|show|remove}
    p_fac = top.add_parser(
        "factory",
        help="manage git-backed factory knowledge repositories",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Unified factories root (default ~/.local/state/runweld/factories, or $RUNWELD_FACTORIES_DIR):
  <factories_root>/
    <name>/
      factory.toml                     # default executors, profiles & cleanup settings
      shared/lessons.md                # shared lessons for all projects
      projects/<slug>/project.toml     # remote, checks, runtime, finish, executor overrides
      projects/<slug>/AGENTS.md        # project agent instructions (zero target-repo footprint)
      projects/<slug>/lessons.md       # accumulated lessons for this project

Examples:
  runweld factory root                                      # inspect unified factories directory
  runweld factory root ~/Documents/Runweld                  # optional custom directory for factories
  runweld factory init personal \\
    --primary-provider codex --primary-model gpt-5.4 \\
    --secondary-provider codex --secondary-model gpt-5.4-mini
  runweld factory clone work git@github.com:org/work-factory.git
  runweld factory add custom ~/custom-factory               # register an existing local clone
  runweld factory list
  runweld factory show personal
  runweld help guide factory""",
    )
    s_fac = p_fac.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_fac_root = s_fac.add_parser("root", help="inspect or configure the unified factories storage directory")
    p_fac_root.add_argument("path", nargs="?", metavar="PATH", help="set the unified directory where factories are created/cloned")
    p_fac_root.add_argument("--reset", action="store_true", help="reset back to default ($RUNWELD_STATE_DIR/factories)")
    _add_json(p_fac_root)
    p_fac_root.set_defaults(handler=factory.cmd_factory_root)

    p_fac_init = s_fac.add_parser("init", help="initialize a factory repository (default: <factories_root>/<name>) and register it")
    p_fac_init.add_argument("name", metavar="NAME", help="lowercase factory name (e.g. work, personal)")
    p_fac_init.add_argument("path", nargs="?", metavar="PATH", help="optional custom path (defaults to <factories_root>/<name>)")
    p_fac_init.add_argument("--git", action="store_true", help="initialize a Git repository inside the factory directory")
    p_fac_init.add_argument("--remote", metavar="URL", help="optional Git remote URL (implies --git and configures origin)")
    _add_executor_flags(p_fac_init)
    _add_json(p_fac_init)
    p_fac_init.set_defaults(handler=factory.cmd_factory_init)

    p_fac_clone = s_fac.add_parser("clone", help="clone a remote git factory repo into <factories_root>/<name> and register it")
    p_fac_clone.add_argument("name", metavar="NAME", help="lowercase factory name (e.g. work, personal)")
    p_fac_clone.add_argument("url", metavar="URL", help="Git URL (or path) of the factory repository to clone")
    p_fac_clone.add_argument("path", nargs="?", metavar="PATH", help="optional custom path (defaults to <factories_root>/<name>)")
    p_fac_clone.add_argument("--branch", help="optional Git branch or tag to check out")
    _add_json(p_fac_clone)
    p_fac_clone.set_defaults(handler=factory.cmd_factory_clone)

    p_fac_add = s_fac.add_parser("add", help="register an existing factory repository clone on this machine")
    p_fac_add.add_argument("name", metavar="NAME", help="lowercase factory name")
    p_fac_add.add_argument("path", metavar="PATH", help="path to existing factory repo containing factory.toml")
    _add_json(p_fac_add)
    p_fac_add.set_defaults(handler=factory.cmd_factory_add)

    p_fac_list = s_fac.add_parser("list", help="list registered factories")
    _add_json(p_fac_list)
    p_fac_list.set_defaults(handler=factory.cmd_factory_list)

    p_fac_show = s_fac.add_parser("show", help="show factory config and projects")
    p_fac_show.add_argument("name", nargs="?", metavar="NAME", help="factory name (optional if only one registered)")
    _add_json(p_fac_show)
    p_fac_show.set_defaults(handler=factory.cmd_factory_show)

    p_fac_rm = s_fac.add_parser("remove", help="unregister a factory on this machine (keeps repo files on disk)")
    p_fac_rm.add_argument("name", metavar="NAME", help="factory name to unregister")
    p_fac_rm.add_argument("--force", action="store_true", help="also unlink all projects belonging to this factory")
    _add_json(p_fac_rm)
    p_fac_rm.set_defaults(handler=factory.cmd_factory_remove)

    # 3. project {onboard|link|unlink|list|show|secrets|lesson}
    p_prj = top.add_parser(
        "project",
        help="onboard, link, inspect projects, secrets, and lessons (zero target-repo footprint)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  # 1. Inspect checks and factory defaults in a Git checkout (read-only):
  runweld project onboard --factory personal --check

  # 2. Register the checkout and store project settings in the factory:
  runweld project onboard --factory personal --finish-how ff-only --finish-target main

  # 3. On another machine, link a checkout to an existing project.toml (auto-matches git remote):
  runweld project link --factory personal

  # 4. Inspect merged config, add lessons, or initialize 0600 machine-local test credentials:
  runweld project show
  runweld project lesson add --text "Always run scripts/check before commit" --role implementer
  runweld project secrets --init

  # Full guide: runweld help guide factory""",
    )
    s_prj = p_prj.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_prj_onb = s_prj.add_parser(
        "onboard",
        help="inspect (--check) or onboard current Git repo into a factory",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  runweld project onboard --factory personal --check
  runweld project onboard --factory work --phase-check "npm run lint" --full-check "npm test"
  runweld project onboard --factory personal --port --data-dir --finish-how merge-request --finish-target main""",
    )
    p_prj_onb.add_argument("-f", "--factory", help="target factory name (auto-selected if only one registered)")
    p_prj_onb.add_argument("--slug", help="project slug inside factory (default: repository directory name)")
    p_prj_onb.add_argument("--check", action="store_true", help="read-only onboarding diagnostic")
    _add_json(p_prj_onb)
    _add_executor_flags(p_prj_onb)
    p_prj_onb.add_argument("--phase-check", action="append", help="check command run per phase (repeatable)")
    p_prj_onb.add_argument("--full-check", action="append", help="full verification check command (repeatable)")
    req_g = p_prj_onb.add_mutually_exclusive_group()
    req_g.add_argument("--required-check", action="append", help="mandatory check command (repeatable)")
    req_g.add_argument("--no-required-checks", action="store_true", help="mark no checks mandatory")
    p_prj_onb.add_argument("--build", help="optional informational build command (add to --full-check/--required-check to gate review)")
    p_prj_onb.add_argument("--port", action=argparse.BooleanOptionalAction, default=None, help="allocate a local port per task (injected as RUNWELD_PORT)")
    p_prj_onb.add_argument("--data-dir", action=argparse.BooleanOptionalAction, default=None, help="allocate an isolated data_dir per task (injected as RUNWELD_DATA_DIR)")
    p_prj_onb.add_argument("--workspace", choices=WORKSPACE_MODES, help="default task workspace mode (worktree|branch)")
    env_g = p_prj_onb.add_mutually_exclusive_group()
    env_g.add_argument("--env-file", action="append", help="untracked repo-relative env file copied into each worktree (repeatable)")
    env_g.add_argument("--no-env-files", action="store_true", help="disable copying env files into task worktrees")
    p_prj_onb.add_argument("--dev", help="optional isolated dev server / app launch command (can use RUNWELD_PORT and RUNWELD_DATA_DIR)")
    p_prj_onb.add_argument("--url", help="optional dev server URL (empty for non-web/Electron apps)")
    p_prj_onb.add_argument("--e2e", help="optional E2E/UI verification command or instructions (propagated to run.toml and verifier brief)")
    setup_g = p_prj_onb.add_mutually_exclusive_group()
    setup_g.add_argument("--setup", help="worktree setup command")
    setup_g.add_argument("--no-setup", action="store_true", help="disable worktree setup command")
    p_prj_onb.add_argument("--finish-how", choices=FINISH_MODES, help="default finish strategy")
    p_prj_onb.add_argument("--finish-target", help="default target branch (e.g. main)")
    p_prj_onb.add_argument("--delete-backups", action=argparse.BooleanOptionalAction, default=None, help="delete backup branches after merge")
    p_prj_onb.add_argument("--delete-branch", action=argparse.BooleanOptionalAction, default=None, help="delete merged task branch after cleanup")
    p_prj_onb.set_defaults(handler=factory.cmd_project_onboard)

    p_prj_link = s_prj.add_parser("link", help="link current Git checkout to an existing project.toml in a factory")
    p_prj_link.add_argument("-f", "--factory", help="factory name")
    p_prj_link.add_argument("--slug", help="project slug (auto-matched by git remote or repo name if omitted)")
    _add_json(p_prj_link)
    p_prj_link.set_defaults(handler=factory.cmd_project_link)

    p_prj_unlink = s_prj.add_parser("unlink", help="unlink a project checkout from this machine (keeps factory files)")
    p_prj_unlink.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_unlink.add_argument("-f", "--factory", help="factory name")
    _add_json(p_prj_unlink)
    p_prj_unlink.set_defaults(handler=factory.cmd_project_unlink)

    p_prj_list = s_prj.add_parser("list", help="list linked projects across factories")
    p_prj_list.add_argument("-f", "--factory", help="filter by factory name")
    _add_json(p_prj_list)
    p_prj_list.set_defaults(handler=factory.cmd_project_list)

    p_prj_show = s_prj.add_parser("show", help="show merged project config and factory knowledge paths")
    p_prj_show.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_show.add_argument("-f", "--factory", help="factory name")
    _add_json(p_prj_show)
    p_prj_show.set_defaults(handler=factory.cmd_project_show)

    p_prj_schema = s_prj.add_parser(
        "schema",
        help="show complete schema, env vars, inheritance, and field semantics for factory.toml, project.toml, and run.toml",
    )
    _add_json(p_prj_schema)
    p_prj_schema.set_defaults(handler=factory.cmd_project_schema)

    p_prj_val = s_prj.add_parser(
        "validate",
        help="validate effective project configuration, AGENTS.md, env_files, checks, runtime, and finish settings",
    )
    p_prj_val.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_val.add_argument("-f", "--factory", help="factory name")
    _add_json(p_prj_val)
    p_prj_val.set_defaults(handler=factory.cmd_project_validate)

    p_prj_sec = s_prj.add_parser("secrets", help="inspect or initialize machine-local test credentials file (mode 0600)")
    p_prj_sec.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_sec.add_argument("-f", "--factory", help="factory name")
    p_prj_sec.add_argument("--init", action="store_true", help="create a 0600 template file if missing")
    _add_json(p_prj_sec)
    p_prj_sec.set_defaults(handler=factory.cmd_project_secrets)

    p_prj_lsn = s_prj.add_parser("lesson", help="record or view institutional lessons in factory repo")
    s_prj_lsn = p_prj_lsn.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_lsn_add = s_prj_lsn.add_parser("add", help="append a lesson to project or shared factory lessons.md")
    p_lsn_add.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug (default: cwd)")
    p_lsn_add.add_argument("-f", "--factory", help="factory name")
    p_lsn_add.add_argument("--text", required=True, help="lesson description")
    p_lsn_add.add_argument("--role", default="all", help="target role (all, implementer, reviewer, judge, planner)")
    p_lsn_add.add_argument("--shared", action="store_true", help="record in factory-wide shared/lessons.md")
    _add_json(p_lsn_add)
    p_lsn_add.set_defaults(handler=factory.cmd_project_lesson_add)

    p_lsn_list = s_prj_lsn.add_parser("list", help="print project and shared factory lessons")
    p_lsn_list.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug (default: cwd)")
    p_lsn_list.add_argument("-f", "--factory", help="factory name")
    _add_json(p_lsn_list)
    p_lsn_list.set_defaults(handler=factory.cmd_project_lesson_list)

    # 4. next
    p_next = top.add_parser("next", help="show current stage, next actions, and progressive instructions")
    _add_opt_id(p_next)
    p_next.add_argument("--details", action="store_true", help="include project knowledge and verbatim stage instructions")
    _add_json(p_next)
    p_next.set_defaults(handler=cmd_next)

    # 5. task {start|list|status|setup|path|config|executors|complete|cancel}
    p_task = top.add_parser("task", help="manage isolated tasks, run configs, executors, and external worktrees")
    s_task = p_task.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_ts = s_task.add_parser("start", help="create a new task with its own branch, external worktree, and state")
    p_ts.add_argument("id", metavar="TASK_ID", help="lowercase task slug (e.g. report-search)")
    _add_project_flags(p_ts)
    p_ts.add_argument("--goal", required=True, help="clear description of what the task achieves")
    p_ts.add_argument("--bug", action="store_true", help="start as a bug-reproduction task (`clarify bug`)")
    p_ts.add_argument("--base", help="base Git commit/ref (default: HEAD)")
    p_ts.add_argument("--workspace", choices=WORKSPACE_MODES, help="workspace isolation mode (worktree|branch)")
    p_ts.add_argument("--finish-how", choices=FINISH_MODES, help="override finish strategy")
    p_ts.add_argument("--finish-target", help="override target branch")
    p_ts.add_argument("--delete-backups", action=argparse.BooleanOptionalAction, default=None)
    p_ts.add_argument("--delete-branch", action=argparse.BooleanOptionalAction, default=None)
    p_ts.add_argument("--profile", default=None, help="Executor profile name from factory.toml")
    p_ts.add_argument("--auto", action="store_true", help="immediately invoke the engine router after creating the task")
    p_ts.add_argument("--detach", action="store_true", help="with --auto, return after a confirmed start or immediate outcome")
    p_ts.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_executor_flags(p_ts)
    _add_json(p_ts)
    p_ts.set_defaults(handler=base.cmd_task_start)

    p_tl = s_task.add_parser("list", help="list active tasks (global outside a repo, project-scoped inside one)")
    _add_project_flags(p_tl)
    p_tl.add_argument("--all", action="store_true", help="include completed, cancelled, and merged tasks")
    p_tl.add_argument("--all-projects", action="store_true", help="list across all projects even when inside a repo")
    _add_json(p_tl)
    p_tl.set_defaults(handler=base.cmd_task_list)

    p_tst = s_task.add_parser("status", help="show detailed state for a task")
    _add_opt_id(p_tst)
    p_tst.add_argument("--details", action="store_true", help="show phases and breakdown")
    _add_json(p_tst)
    p_tst.set_defaults(handler=base.cmd_task_status)

    p_tsu = s_task.add_parser("setup", help="preview or execute worktree setup")
    _add_opt_id(p_tsu)
    p_tsu.add_argument("--preview", action="store_true", help="show setup environment without running")
    _add_json(p_tsu)
    p_tsu.set_defaults(handler=base.cmd_task_setup)

    p_tp = s_task.add_parser("path", help="print path to task dir or artifact subdir")
    _add_opt_id(p_tp)
    p_tp.add_argument("area", nargs="?", help="optional subdirectory name")
    p_tp.set_defaults(handler=base.cmd_task_path)

    p_tcfg = s_task.add_parser("config", help="inspect or validate task (or project) run configuration")
    s_tcfg = p_tcfg.add_subparsers(dest="action", metavar="ACTION", required=True)
    for act in ("show", "check"):
        p_tcfga = s_tcfg.add_parser(act, help=f"{act} task or project run configuration")
        _add_opt_id(p_tcfga)
        _add_json(p_tcfga)
        p_tcfga.set_defaults(handler=base.cmd_task_config)

    p_tex = s_task.add_parser("executors", help="show resolved primary, secondary, and per-role executors")
    _add_opt_id(p_tex)
    _add_json(p_tex)
    p_tex.set_defaults(handler=base.cmd_task_executors)

    for outcome_cmd in ("complete", "cancel"):
        p_tc = s_task.add_parser(outcome_cmd, help=f"close a task early as `{outcome_cmd}`")
        _add_opt_id(p_tc)
        p_tc.add_argument("--by", required=True, help="person closing the task")
        p_tc.add_argument("--reason", required=True, help="reason for closure")
        _add_json(p_tc)
        kind = "completed" if outcome_cmd == "complete" else "cancelled"
        p_tc.set_defaults(handler=lambda a, k=kind: base.cmd_task_close(a, outcome_kind=k))

    # 6. profile {list|add|use}
    p_pr_top = top.add_parser("profile", help="manage named executor profiles in factory.toml")
    s_pr_top = p_pr_top.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_apr_l = s_pr_top.add_parser("list", help="list executor profiles defined in factory.toml")
    _add_project_flags(p_apr_l)
    _add_json(p_apr_l)
    p_apr_l.set_defaults(handler=runtime_ops.cmd_profile_list)

    p_apr_a = s_pr_top.add_parser("add", help="add or update a named executor profile in factory.toml")
    p_apr_a.add_argument("name", metavar="NAME", help="lowercase profile slug (e.g. codex, claude)")
    p_apr_a.add_argument("-f", "--factory", help="factory name (auto-detected from cwd or single factory)")
    p_apr_a.add_argument("--primary-provider", required=True, help="primary executor provider name")
    p_apr_a.add_argument("--primary-model", required=True, help="primary executor model name")
    p_apr_a.add_argument("--primary-effort", help="optional primary effort level")
    p_apr_a.add_argument("--secondary-provider", required=True, help="secondary executor provider name")
    p_apr_a.add_argument("--secondary-model", required=True, help="secondary executor model name")
    p_apr_a.add_argument("--secondary-effort", help="optional secondary effort level")
    p_apr_a.add_argument("--default", action="store_true", help="set as factory default_profile")
    _add_json(p_apr_a)
    p_apr_a.set_defaults(handler=runtime_ops.cmd_profile_add)

    p_apr_u = s_pr_top.add_parser(
        "use",
        help="apply an executor profile to a task (default), project (`--project`), or factory (`--factory`)",
    )
    p_apr_u.add_argument("name", metavar="NAME", help="executor profile name from factory.toml")
    p_apr_u.add_argument("id", nargs="?", metavar="TASK_ID", help="task ID (or <project>/<task_id>; auto-detected in worktree)")
    p_apr_u.set_defaults(set_factory=False, set_project=False)
    p_apr_u.add_argument(
        "-f",
        "--factory",
        action=_ScopeOptionAction,
        flag_dest="set_factory",
        metavar="FACTORY",
        help="factory selector, or bare `--factory` to set factory default_profile",
    )
    p_apr_u.add_argument(
        "-p",
        "--project",
        action=_ScopeOptionAction,
        flag_dest="set_project",
        metavar="PROJECT",
        help="project selector, or bare `--project` to set project.toml profile",
    )
    _add_json(p_apr_u)
    p_apr_u.set_defaults(handler=runtime_ops.cmd_profile_use)

    # 7. ui (global multi-project desktop dashboard daemon)
    p_ui = top.add_parser(
        "ui",
        help="global read-only dashboard daemon (127.0.0.1)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  runweld ui                         # start daemon if needed and open Runweld UI
  runweld ui open my-task            # deep-link to a task in the current or specified project
  runweld ui start --port 7340       # start background daemon explicitly
  runweld ui status                  # check daemon URL, PID, and project/task counts
  runweld ui stop                    # stop only the dashboard, leaving execution alone
  runweld ui serve --port 7340       # run foreground server (e.g. for launchd/systemd)""",
    )
    p_ui.add_argument("--port", type=int, help="local loopback port (default: 7340)")
    p_ui.add_argument("--no-open", action="store_true", help="do not open a browser window")
    _add_project_flags(p_ui)
    _add_json(p_ui)
    p_ui.set_defaults(handler=cmd_ui, ui_action=None)
    s_ui = p_ui.add_subparsers(dest="ui_action", metavar="ACTION", required=False)

    p_ui_st = s_ui.add_parser("start", help="start the global UI daemon in the background")
    p_ui_st.add_argument("--port", type=int, help="local loopback port (default: 7340)")
    _add_json(p_ui_st)
    p_ui_st.set_defaults(handler=cmd_ui)

    p_ui_sp = s_ui.add_parser("stop", help="stop the running global UI daemon")
    _add_json(p_ui_sp)
    p_ui_sp.set_defaults(handler=cmd_ui)

    p_ui_su = s_ui.add_parser("status", help="show global UI daemon status")
    _add_json(p_ui_su)
    p_ui_su.set_defaults(handler=cmd_ui)

    p_ui_sv = s_ui.add_parser("serve", help="run the global UI HTTP server in the foreground")
    p_ui_sv.add_argument("--port", type=int, help="local loopback port (default: 7340; pass 0 for ephemeral)")
    p_ui_sv.set_defaults(handler=cmd_ui)

    p_ui_op = s_ui.add_parser("open", help="open the global UI (optionally focused on a project/task)")
    _add_opt_id(p_ui_op)
    p_ui_op.add_argument("--port", type=int, help="local loopback port (default: 7340)")
    p_ui_op.add_argument("--no-open", action="store_true", help="print URL without opening browser")
    _add_json(p_ui_op)
    p_ui_op.set_defaults(handler=cmd_ui)

    # 8. run (autonomous engine across the full task lifecycle until the next human gate)
    p_run = top.add_parser(
        "run",
        help="drive autonomous work to the next checkpoint or blocker",
        description="Foreground and detached runs require local herdr-core (hc), auto-started on clean runs when installed. "
                    "The execution daemon starts automatically. Closing the client leaves work running.",
        epilog="Inspect an interrupted step with `runweld task status [TASK_ID] --details` and "
               "`runweld next [TASK_ID] --details`. Check the log and worktree before acknowledging "
               "needs_inspection. Approvals, live workers and round limits still guard resumption.",
    )
    _add_opt_id(p_run)
    p_run.add_argument("--max-parallel", type=int, default=3, help="maximum concurrent phases in build (default: 3)")
    p_run.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    p_run.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome")
    p_run.add_argument("--grant-round", action="store_true", help="with human consent, grant one more judge round at max_auto_rounds")
    p_run.add_argument("--clear-blocker", action="store_true", help="acknowledge an inspected interruption or clear a resolved non-round build blocker and resume")
    _add_json(p_run)
    p_run.set_defaults(handler=runtime_ops.cmd_run)

    # 8b. stop (safely stop a live running task without cancelling it)
    p_stop = top.add_parser(
        "stop",
        help="stop only the selected task's run and workers",
        description="Stop this task's run and workers without cancelling the task. "
                    "A confirmed stop persists across daemon restarts until you explicitly resume with `runweld run [TASK_ID]`.",
    )
    _add_opt_id(p_stop)
    _add_json(p_stop)
    p_stop.set_defaults(handler=runtime_ops.cmd_stop)

    p_daemon = top.add_parser(
        "daemon",
        help="manage the local execution daemon",
        description="One execution daemon per RUNWELD_STATE_DIR coordinates authorized runs independently of the UI.",
    )
    s_daemon = p_daemon.add_subparsers(dest="l2", metavar="ACTION", required=True)
    for action, help_text in (
        ("start", "start the daemon and reconcile authorized runs across tasks"),
        ("stop", "stop coordination while live hc workers continue. Use `runweld stop [TASK_ID]` to stop a task"),
        ("status", "show daemon status, log path and pending notifications with causes and next actions"),
    ):
        p_daemon_action = s_daemon.add_parser(action, help=help_text, description=help_text)
        _add_json(p_daemon_action)
        p_daemon_action.set_defaults(handler=runtime_ops.cmd_daemon)

    # 10. tools (inspect, list models, and test installed CLI agent runners: agy, codex, opencode)
    p_tools = top.add_parser("tools", help="inspect, list models, and test installed CLI agent runners (agy, codex, opencode)")
    s_tools = p_tools.add_subparsers(dest="l2", metavar="ACTION", required=False)
    p_tools.set_defaults(handler=runtime_ops.cmd_tools_check)
    _add_json(p_tools)

    p_tchk = s_tools.add_parser("check", help="probe git, registered CLI agent runners and the local hc server")
    _add_json(p_tchk)
    p_tchk.set_defaults(handler=runtime_ops.cmd_tools_check)

    p_tmod = s_tools.add_parser("models", help="list available models and reasoning efforts for a CLI runner")
    p_tmod.add_argument("provider", help="runner name (agy|codex|opencode)")
    p_tmod.add_argument("--refresh", action="store_true", help="query the runner for models (it may use a local cache)")
    _add_json(p_tmod)
    p_tmod.set_defaults(handler=runtime_ops.cmd_tools_models)

    p_ttest = s_tools.add_parser("test", help="run a minimal read-only connection test against a runner")
    p_ttest.add_argument("provider", help="runner name (agy|codex|opencode)")
    p_ttest.add_argument("--model", help="optional model identifier")
    p_ttest.add_argument("--effort", help="optional reasoning effort")
    _add_json(p_ttest)
    p_ttest.set_defaults(handler=runtime_ops.cmd_tools_test)

    # 11. skills (install, inspect, or uninstall global `/runweld` agent skill)
    p_sk = top.add_parser(
        "skills",
        help="install, inspect, or uninstall the global `/runweld` skill for AI coding clients",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Supported targets (global user directories — zero target-repo footprint):
  agents    ~/.agents/skills/runweld          (Codex / OpenCode / Agent Skills spec)
  codex     $CODEX_HOME/skills/runweld        (or ~/.codex/skills/runweld)
  claude    ~/.claude/skills/runweld          (Claude Code)
  agy       ~/.gemini/config/skills/runweld   (Antigravity CLI)
  opencode  ~/.config/opencode/skills/runweld (OpenCode)

Examples:
  runweld skills install                      # auto-detect installed clients + ~/.agents
  runweld skills install --target all         # install for every supported client
  runweld skills status                       # verify installed skill versions & hashes
  runweld skills uninstall --target claude    # remove from one client""",
    )
    s_sk = p_sk.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_sk_i = s_sk.add_parser("install", help="install the global `/runweld` skill into detected or selected client directories")
    p_sk_i.add_argument(
        "--target",
        action="append",
        choices=("auto", "all", "agents", "codex", "claude", "agy", "opencode"),
        help="target client(s) to install into (repeatable; default: auto)",
    )
    p_sk_i.add_argument("--home", help="override home directory (useful for testing)")
    _add_json(p_sk_i)
    p_sk_i.set_defaults(handler=skills.cmd_skills_install)

    p_sk_s = s_sk.add_parser("status", help="show installation status and version parity for all supported clients")
    p_sk_s.add_argument("--home", help="override home directory (useful for testing)")
    _add_json(p_sk_s)
    p_sk_s.set_defaults(handler=skills.cmd_skills_status)

    p_sk_u = s_sk.add_parser("uninstall", help="remove the installed global `/runweld` skill from selected client directories")
    p_sk_u.add_argument(
        "--target",
        action="append",
        choices=("all", "agents", "codex", "claude", "agy", "opencode"),
        help="target client(s) to uninstall from (repeatable; default: all)",
    )
    p_sk_u.add_argument("--home", help="override home directory (useful for testing)")
    _add_json(p_sk_u)
    p_sk_u.set_defaults(handler=skills.cmd_skills_uninstall)

    # 12. approve (checkpoint approval with deterministic handoff)
    p_app = top.add_parser(
        "approve",
        help="approve the current stage checkpoint (clarify/prototype/spec/plan/human-gate) with automatic handoff",
    )
    _add_opt_id(p_app)
    p_app.add_argument("--by", default="Human", help="approving human (default: Human)")
    p_app.add_argument("--words", default="Approved", help="approval words (default: Approved)")
    p_app.add_argument("--revision", help="expected plan or acceptance-page revision hash (refuses on mismatch)")
    p_app.add_argument("--none", action="store_true", help="confirm no product rule changes (`spec` stage)")
    p_app.add_argument("--reason", help="rationale (required with --none on `spec`, or summary fallback on `clarify`/`prototype`)")
    p_app.add_argument("--artifact", help="artifact path (for `clarify bug` or `prototype`)")
    p_app.add_argument("--command", help="reproduction command (for `clarify bug`)")
    p_app.add_argument("--run", action="store_true", help="continue driving the next stage automatically (default behavior)")
    p_app.add_argument("--no-auto", action="store_true", help="record approval and open the next stage without dispatching workers")
    p_app.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome for autonomous work (requires local hc)")
    p_app.add_argument("--no-handoff", action="store_true", help="skip automatic handoff generation")
    p_app.add_argument("--max-parallel", type=int, default=3, help="maximum concurrent phases in build (default: 3)")
    p_app.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_app)
    p_app.set_defaults(handler=runtime_ops.cmd_approve)

    # 12. skip (skip optional discovery stages)
    p_skip = top.add_parser("skip", help="skip an optional discovery stage (`clarify` feature or `prototype`)")
    _add_opt_id(p_skip)
    p_skip.add_argument("--by", default="Human", help="human confirming the skip (default: Human)")
    p_skip.add_argument("--words", default=None, help="human's exact confirmation words (defaults to --reason)")
    p_skip.add_argument("--reason", default="Skipped", help="reason for skipping (default: Skipped)")
    p_skip.add_argument("--no-auto", action="store_true", help="record skip and open the next stage without dispatching workers")
    p_skip.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome for autonomous work (requires local hc)")
    p_skip.add_argument("--max-parallel", type=int, default=3, help="maximum concurrent phases in build (default: 3)")
    p_skip.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_skip)
    p_skip.set_defaults(handler=runtime_ops.cmd_skip)

    # 14. handoff (write deterministic durable handoff.md from state or custom text/file)
    p_ho = top.add_parser("handoff", help="write durable `<task>/handoff.md` from task state (or custom `--text`/`--file`)")
    _add_opt_id(p_ho)
    ho_src = p_ho.add_mutually_exclusive_group()
    ho_src.add_argument("--text", help="custom Markdown handoff content")
    ho_src.add_argument("--file", help="path to custom Markdown handoff file")
    p_ho.add_argument("--summary", help="optional short handoff summary")
    _add_json(p_ho)
    p_ho.set_defaults(handler=runtime_ops.cmd_handoff)

    # 14. prune (prune expired ephemeral briefs/ and logs/)
    p_prn = top.add_parser("prune", help="prune expired ephemeral task files (briefs/ and logs/)")
    p_prn.add_argument(
        "--days",
        type=int,
        default=None,
        help="retention window in days (default: factory retention_days or 30; 0 disables)",
    )
    p_prn.add_argument("--dry-run", action="store_true", help="report what would be pruned without deleting files")
    _add_json(p_prn)
    p_prn.set_defaults(handler=runtime_ops.cmd_prune)

    # 15. update (update installed Runweld CLI, refresh managed skills, and restart running daemons)
    p_upd = top.add_parser(
        "update",
        help="update the installed Runweld CLI, refresh managed `/runweld` skills, and restart running daemons",
        description="Install the latest published stable Runweld release, refresh already-installed Runweld-managed "
                    "`/runweld` skill targets, and restart running `runweld ui` and `runweld daemon` processes "
                    "(unless `--no-restart` is passed).",
    )
    p_upd.add_argument("--prefix", help="installation prefix (default: ~/.local)")
    p_upd.add_argument("--no-restart", action="store_true", help="do not restart running `runweld ui` or `runweld daemon` processes after updating")
    p_upd.set_defaults(handler=base.cmd_update)

    # =========================================================================
    # 9 WORKFLOW STAGES: clarify, prototype, spec, plan, build, review, judge, human-gate, finish
    # =========================================================================

    # Stage 1: clarify {start|save|done|skip|bug|guide}
    p_cl = top.add_parser("clarify", help="Stage 1: feature interview or bug reproduction (`clarify bug`)")
    s_cl = p_cl.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_cl_s = s_cl.add_parser("start", help="start feature clarify interview")
    _add_opt_id(p_cl_s)
    _add_json(p_cl_s)
    p_cl_s.set_defaults(handler=discovery.cmd_clarify_start)

    p_cl_sv = s_cl.add_parser("save", help="save clarify progress, settled Q&A, or open questions")
    _add_opt_id(p_cl_sv)
    p_cl_sv.add_argument("--result", help="summary of settled decisions")
    p_cl_sv.add_argument("--context", help="Markdown context or proposal shown to the human before the question")
    p_cl_sv.add_argument("--option", action="append", help="choice offered to the human (repeatable)")
    p_cl_sv.add_argument("--answer", help="answer recorded for `--question` or `--clear-questions`")
    qg = p_cl_sv.add_mutually_exclusive_group()
    qg.add_argument("--question", action="append", help="record an open human question, or settled Q&A when paired with `--answer` (repeatable)")
    qg.add_argument("--clear-questions", action="store_true", help="archive open questions as answered and clear them")
    _add_json(p_cl_sv)
    p_cl_sv.set_defaults(handler=discovery.cmd_clarify_save)

    p_cl_d = s_cl.add_parser("done", help="complete clarify (refuses while open questions remain)")
    _add_opt_id(p_cl_d)
    p_cl_d.add_argument("--result", required=True, help="final shared understanding summary")
    p_cl_d.add_argument("--by", required=True, help="human confirming clarify completion")
    p_cl_d.add_argument("--words", required=True, help="human's exact words confirming clarify completion")
    _add_json(p_cl_d)
    p_cl_d.set_defaults(handler=discovery.cmd_clarify_done)

    p_cl_sk = s_cl.add_parser("skip", help="skip clarify with explicit human confirmation")
    _add_opt_id(p_cl_sk)
    p_cl_sk.add_argument("--by", required=True, help="human confirming the skip")
    p_cl_sk.add_argument("--words", required=True, help="human's exact words confirming clarify skip")
    p_cl_sk.add_argument("--reason", default=None, help="optional reason summary (defaults to --words)")
    _add_json(p_cl_sk)
    p_cl_sk.set_defaults(handler=discovery.cmd_clarify_skip)

    p_cl_gd = s_cl.add_parser("guide", help="print clarify guide")
    p_cl_gd.set_defaults(handler=discovery.cmd_clarify_guide)

    # Stage 1b: clarify bug {start|save|done|guide} (NO skip!)
    p_cb = s_cl.add_parser("bug", help="bug discussion & reproduction branch (no skip)")
    s_cb = p_cb.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_cb_s = s_cb.add_parser("start", help="start bug reproduction on base commit")
    _add_opt_id(p_cb_s)
    _add_json(p_cb_s)
    p_cb_s.set_defaults(handler=discovery.cmd_clarify_bug_start)

    p_cb_sv = s_cb.add_parser("save", help="save bug investigation notes, settled Q&A, or open questions")
    _add_opt_id(p_cb_sv)
    p_cb_sv.add_argument("--result", help="current hypothesis or findings")
    p_cb_sv.add_argument("--context", help="Markdown context or proposal shown to the human before the question")
    p_cb_sv.add_argument("--option", action="append", help="choice offered to the human (repeatable)")
    p_cb_sv.add_argument("--answer", help="answer recorded for `--question` or `--clear-questions`")
    bqg = p_cb_sv.add_mutually_exclusive_group()
    bqg.add_argument("--question", action="append", help="record an open question, or settled Q&A when paired with `--answer` (repeatable)")
    bqg.add_argument("--clear-questions", action="store_true", help="archive open questions as answered and clear them")
    _add_json(p_cb_sv)
    p_cb_sv.set_defaults(handler=discovery.cmd_clarify_bug_save)

    p_cb_d = s_cb.add_parser("done", help="confirm root cause, command, and red-test artifact")
    _add_opt_id(p_cb_d)
    p_cb_d.add_argument("--result", required=True, help="confirmed root cause")
    p_cb_d.add_argument("--command", required=True, help="command that reproduces the bug")
    p_cb_d.add_argument("--artifact", required=True, help="path to red-test patch/artifact file")
    p_cb_d.add_argument("--by", required=True, help="human confirming bug reproduction")
    p_cb_d.add_argument("--words", required=True, help="human's exact words confirming bug reproduction")
    _add_json(p_cb_d)
    p_cb_d.set_defaults(handler=discovery.cmd_clarify_bug_done)

    p_cb_gd = s_cb.add_parser("guide", help="print bug reproduction guide")
    p_cb_gd.set_defaults(handler=discovery.cmd_clarify_bug_guide)

    # Stage 2: prototype {start|save|done|skip|guide}
    p_pr = top.add_parser("prototype", help="Stage 2: optional prototype before spec")
    s_pr = p_pr.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_pr_s = s_pr.add_parser("start", help="start prototyping")
    _add_opt_id(p_pr_s)
    _add_json(p_pr_s)
    p_pr_s.set_defaults(handler=discovery.cmd_prototype_start)

    p_pr_sv = s_pr.add_parser("save", help="save prototype progress, artifact, settled Q&A, or open questions")
    _add_opt_id(p_pr_sv)
    p_pr_sv.add_argument("--result", help="notes on prototype variants")
    p_pr_sv.add_argument("--context", help="Markdown context or proposal shown to the human before the question")
    p_pr_sv.add_argument("--option", action="append", help="choice offered to the human (repeatable)")
    p_pr_sv.add_argument("--answer", help="answer recorded for `--question` or `--clear-questions`")
    p_pr_sv.add_argument("--artifact", help="path to prototype file")
    pqg = p_pr_sv.add_mutually_exclusive_group()
    pqg.add_argument("--question", action="append", help="record an open question, or settled Q&A when paired with `--answer` (repeatable)")
    pqg.add_argument("--clear-questions", action="store_true", help="archive open questions as answered and clear them")
    _add_json(p_pr_sv)
    p_pr_sv.set_defaults(handler=discovery.cmd_prototype_save)

    p_pr_d = s_pr.add_parser("done", help="complete prototype (requires existing artifact)")
    _add_opt_id(p_pr_d)
    p_pr_d.add_argument("--result", required=True, help="chosen variant and rationale")
    p_pr_d.add_argument("--artifact", help="path to prototype file (required if not saved earlier)")
    p_pr_d.add_argument("--by", required=True, help="human confirming prototype choice")
    p_pr_d.add_argument("--words", required=True, help="human's exact words confirming prototype choice")
    _add_json(p_pr_d)
    p_pr_d.set_defaults(handler=discovery.cmd_prototype_done)

    p_pr_sk = s_pr.add_parser("skip", help="skip prototype with explicit human confirmation")
    _add_opt_id(p_pr_sk)
    p_pr_sk.add_argument("--by", required=True, help="human confirming the skip")
    p_pr_sk.add_argument("--words", required=True, help="human's exact words confirming prototype skip")
    p_pr_sk.add_argument("--reason", default=None, help="optional reason summary (defaults to --words)")
    _add_json(p_pr_sk)
    p_pr_sk.set_defaults(handler=discovery.cmd_prototype_skip)

    p_pr_gd = s_pr.add_parser("guide", help="print prototype guide")
    p_pr_gd.set_defaults(handler=discovery.cmd_prototype_guide)

    # Stage 3: spec {list|show|start|check|approve|apply|guide}
    p_sp = top.add_parser("spec", help="Stage 3: OpenSpec *what & why* (`spec.md` -> `docs/spec/`)")
    s_sp = p_sp.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_sp_l = s_sp.add_parser("list", help="list all product rules in docs/spec/")
    _add_project_flags(p_sp_l)
    _add_json(p_sp_l)
    p_sp_l.set_defaults(handler=spec_plan.cmd_spec_list)

    p_sp_sh = s_sp.add_parser("show", help="show a single rule `area#rule` and its archive history")
    p_sp_sh.add_argument("rule_id", metavar="AREA#RULE")
    _add_project_flags(p_sp_sh)
    _add_json(p_sp_sh)
    p_sp_sh.set_defaults(handler=spec_plan.cmd_spec_show)

    p_sp_st = s_sp.add_parser("start", help="create standalone `<task>/spec.md` draft")
    _add_opt_id(p_sp_st)
    _add_json(p_sp_st)
    p_sp_st.set_defaults(handler=spec_plan.cmd_spec_start)

    p_sp_ck = s_sp.add_parser("check", help="validate `<task>/spec.md` against `docs/spec/`")
    _add_opt_id(p_sp_ck)
    p_sp_ck.add_argument("--base", help="optional Git base commit override")
    _add_json(p_sp_ck)
    p_sp_ck.set_defaults(handler=spec_plan.cmd_spec_check)

    p_sp_ap = s_sp.add_parser("approve", help="record human approval of spec and open Stage 4 (`plan`)")
    _add_opt_id(p_sp_ap)
    p_sp_ap.add_argument("--by", required=True, help="approving human")
    p_sp_ap.add_argument("--words", required=True, help="human's approval words")
    p_sp_ap.add_argument("--digest", help="expected spec.md SHA256 digest (refuses if spec changed)")
    p_sp_ap.add_argument("--none", action="store_true", help="explicitly confirm no product rules change")
    p_sp_ap.add_argument("--reason", help="rationale when using --none")
    _add_json(p_sp_ap)
    p_sp_ap.set_defaults(handler=spec_plan.cmd_spec_approve)

    p_sp_ay = s_sp.add_parser("apply", help="apply approved spec to `docs/spec/` (review stage only)")
    _add_opt_id(p_sp_ay)
    _add_json(p_sp_ay)
    p_sp_ay.set_defaults(handler=spec_plan.cmd_spec_apply)

    p_sp_gd = s_sp.add_parser("guide", help="print spec guide and format")
    p_sp_gd.set_defaults(handler=spec_plan.cmd_spec_guide)

    # Stage 4: plan {start|compile|review|approve|base|guide} (NO plan skip!)
    p_pl = top.add_parser("plan", help="Stage 4: implementation plan *how* (mandatory; approval opens build)")
    s_pl = p_pl.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_pl_st = s_pl.add_parser("start", help="create `<task>/plan.md` draft")
    _add_opt_id(p_pl_st)
    _add_json(p_pl_st)
    p_pl_st.set_defaults(handler=spec_plan.cmd_plan_start)

    p_pl_cm = s_pl.add_parser("compile", help="validate and compile `plan.md` into task state")
    _add_opt_id(p_pl_cm)
    _add_json(p_pl_cm)
    p_pl_cm.set_defaults(handler=spec_plan.cmd_plan_compile)

    p_pl_rv = s_pl.add_parser("review", help="validate `summary.md` and print revision hash for approval")
    _add_opt_id(p_pl_rv)
    _add_json(p_pl_rv)
    p_pl_rv.set_defaults(handler=spec_plan.cmd_plan_review)

    p_pl_ap = s_pl.add_parser("approve", help="record human plan approval and immediately open `build`")
    _add_opt_id(p_pl_ap)
    p_pl_ap.add_argument("--revision", required=True, help="revision hash from `runweld plan review`")
    p_pl_ap.add_argument("--by", required=True, help="approving human")
    p_pl_ap.add_argument("--words", required=True, help="human's approval words")
    p_pl_ap.add_argument("--acceptor", help="optional delegated acceptor for human-gate")
    p_pl_ap.add_argument("--authority", help="rationale for delegating acceptance")
    _add_json(p_pl_ap)
    p_pl_ap.set_defaults(handler=spec_plan.cmd_plan_approve)

    p_pl_bs = s_pl.add_parser("base", help="update task base commit")
    p_pl_bs.add_argument("ref", metavar="REF", help="Git commit or branch")
    _add_opt_id(p_pl_bs)
    p_pl_bs.add_argument("--note", help="reason for updating base")
    _add_json(p_pl_bs)
    p_pl_bs.set_defaults(handler=spec_plan.cmd_plan_base)

    p_pl_gd = s_pl.add_parser("guide", help="print plan guide")
    p_pl_gd.set_defaults(handler=spec_plan.cmd_plan_guide)

    # Stage 5: build {start|phase|owner|grant|decision|round|guide}
    p_bd = top.add_parser("build", help="Stage 5: phase execution, territories, decisions, and rounds")
    s_bd = p_bd.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_bd_st = s_bd.add_parser("start", help="initialize worktree setup and print ready phases")
    _add_opt_id(p_bd_st)
    _add_json(p_bd_st)
    p_bd_st.set_defaults(handler=build_review.cmd_build_start)

    p_bd_ph = s_bd.add_parser("phase", help="manage individual build phases")
    s_bd_ph = p_bd_ph.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_ph_s = s_bd_ph.add_parser("start", help="start Phase N")
    p_ph_s.add_argument("n", type=int, metavar="N", help="phase number")
    _add_opt_id(p_ph_s)
    p_ph_s.add_argument("--note", help="optional note (required to reopen a done phase)")
    _add_json(p_ph_s)
    p_ph_s.set_defaults(handler=build_review.cmd_build_phase_start)

    p_ph_b = s_bd_ph.add_parser("brief", help="write implementer brief for Phase N")
    p_ph_b.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ph_b)
    p_ph_b.add_argument("--note", help="extra context for implementer")
    _add_json(p_ph_b)
    p_ph_b.set_defaults(handler=build_review.cmd_build_phase_brief)

    p_ph_r = s_bd_ph.add_parser("report", help="record implementer report for Phase N")
    p_ph_r.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ph_r)
    p_ph_r.add_argument("--became", required=True, help="summary of what changed")
    p_ph_r.add_argument("--commit", action="append", required=True, help="commit SHA (repeatable)")
    p_ph_r.add_argument("--check", nargs=2, action="append", metavar=("CMD", "OUTCOME"), help="phase check outcome")
    p_ph_r.add_argument("--interfaces", default="none")
    _add_json(p_ph_r)
    p_ph_r.set_defaults(handler=build_review.cmd_build_phase_report)

    p_ph_d = s_bd_ph.add_parser("done", help="verify territory & commits and close Phase N")
    p_ph_d.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ph_d)
    _add_json(p_ph_d)
    p_ph_d.set_defaults(handler=build_review.cmd_build_phase_done)

    p_bd_ow = s_bd.add_parser("owner", help="check which phase owns PATH")
    p_bd_ow.add_argument("path", metavar="PATH")
    _add_opt_id(p_bd_ow)
    _add_json(p_bd_ow)
    p_bd_ow.set_defaults(handler=build_review.cmd_build_owner)

    p_bd_gr = s_bd.add_parser("grant", help="grant PATH to an active phase")
    p_bd_gr.add_argument("n", type=int, metavar="N")
    p_bd_gr.add_argument("path", metavar="PATH")
    _add_opt_id(p_bd_gr)
    _add_json(p_bd_gr)
    p_bd_gr.set_defaults(handler=build_review.cmd_build_grant)

    p_bd_dc = s_bd.add_parser("decision", help="record a reversible coordinator decision")
    _add_opt_id(p_bd_dc)
    p_bd_dc.add_argument("--context", help="problem context, evidence, and affected file paths that prompted the decision")
    p_bd_dc.add_argument("--question", required=True, help="specific decision question being resolved")
    p_bd_dc.add_argument("--from", dest="source", required=True, help="originating file, phase, or artifact that raised the question")
    p_bd_dc.add_argument("--answer", required=True, help="self-contained settled decision statement (not a bare yes/no)")
    p_bd_dc.add_argument("--words", help="optional verbatim human confirmation words (kept separate from structured --answer)")
    p_bd_dc.add_argument("--why", required=True, help="rationale explaining why this choice was made")
    p_bd_dc.add_argument("--cost", required=True, help="cost or effort to reverse this decision later")
    p_bd_dc.add_argument("--phase", type=int, help="optional build phase number associated with this decision")
    p_bd_dc.add_argument("--by", default="coordinator", help="decision author (e.g. coordinator, implementer, engine, human)")
    _add_json(p_bd_dc)
    p_bd_dc.set_defaults(handler=build_review.cmd_build_decision)

    p_bd_rn = s_bd.add_parser("round", help="feedback / conflict rounds")
    s_bd_rn = p_bd_rn.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_rn_s = s_bd_rn.add_parser("start", help="open a new round from notes, judge verdict, or --conflict")
    _add_opt_id(p_rn_s)
    p_rn_s.add_argument("--conflict", help="merge conflict reason")
    p_rn_s.add_argument("--run", action="store_true", help="immediately drive the round through review, judge, and land")
    p_rn_s.add_argument("--detach", action="store_true", help="with --run, return after a confirmed start or immediate outcome (requires local hc)")
    p_rn_s.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_rn_s)
    p_rn_s.set_defaults(handler=build_review.cmd_build_round_start)

    p_rn_b = s_bd_rn.add_parser("brief", help="write round brief")
    _add_opt_id(p_rn_b)
    _add_json(p_rn_b)
    p_rn_b.set_defaults(handler=build_review.cmd_build_round_brief)

    p_rn_r = s_bd_rn.add_parser("report", help="record round report")
    _add_opt_id(p_rn_r)
    p_rn_r.add_argument("--became", required=True)
    p_rn_r.add_argument("--commit", action="append", default=[])
    _add_json(p_rn_r)
    p_rn_r.set_defaults(handler=build_review.cmd_build_round_report)

    p_rn_d = s_bd_rn.add_parser("done", help="close round and open verification cycle")
    _add_opt_id(p_rn_d)
    _add_json(p_rn_d)
    p_rn_d.set_defaults(handler=build_review.cmd_build_round_done)

    p_bd_gd = s_bd.add_parser("guide", help="print build guide")
    p_bd_gd.set_defaults(handler=build_review.cmd_build_guide)

    # Stage 6: review {start|checks|brief|finding|complete|verify|fix|guide}
    p_rv = top.add_parser("review", help="Stage 6: parallel checks, code review, E2E verify, and fixes")
    s_rv = p_rv.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_rv_s = s_rv.add_parser("start", help="apply spec, compute gate level, and open review cycle")
    _add_opt_id(p_rv_s)
    p_rv_s.add_argument("--note", help="optional justification if starting before all phases are done")
    _add_json(p_rv_s)
    p_rv_s.set_defaults(handler=build_review.cmd_review_start)

    p_rv_ck = s_rv.add_parser("checks", help="record agent-executed check results")
    s_rv_ck = p_rv_ck.add_subparsers(dest="l3", metavar="ACTION", required=True)
    p_rv_ckr = s_rv_ck.add_parser("record", help="record check exit code bound to exact HEAD")
    _add_opt_id(p_rv_ckr)
    p_rv_ckr.add_argument("--cmd", required=True, help="check command string")
    p_rv_ckr.add_argument("--exit", dest="exit_code", type=int, required=True, help="process exit code")
    p_rv_ckr.add_argument("--head", help="commit SHA tested (default: current HEAD)")
    p_rv_ckr.add_argument("--log", help="optional path to saved check output log")
    _add_json(p_rv_ckr)
    p_rv_ckr.set_defaults(handler=build_review.cmd_review_checks_record)

    p_rv_b = s_rv.add_parser("brief", help="write reviewer brief")
    _add_opt_id(p_rv_b)
    _add_json(p_rv_b)
    p_rv_b.set_defaults(handler=build_review.cmd_review_brief)

    p_rv_f = s_rv.add_parser("finding", help="record review finding (requires --assignment and --range)")
    _add_opt_id(p_rv_f)
    p_rv_f.add_argument("--assignment", required=True)
    p_rv_f.add_argument("--range", required=True)
    p_rv_f.add_argument("--kind", required=True, choices=FINDING_KINDS)
    p_rv_f.add_argument("--where", help="FILE:LINE (required for defects)")
    p_rv_f.add_argument("--source")
    p_rv_f.add_argument("--text", required=True)
    p_rv_f.add_argument("--again", help="prior defect ID if this finding survived a fix")
    _add_json(p_rv_f)
    p_rv_f.set_defaults(handler=build_review.cmd_review_finding)

    p_rv_c = s_rv.add_parser("complete", help="attest review completion for exact assignment and range")
    _add_opt_id(p_rv_c)
    p_rv_c.add_argument("--assignment", required=True)
    p_rv_c.add_argument("--range", required=True)
    _add_json(p_rv_c)
    p_rv_c.set_defaults(handler=build_review.cmd_review_complete)

    p_rv_v = s_rv.add_parser("verify", help="E2E verify briefs, results, and browser runner")
    s_rv_v = p_rv_v.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_vv_b = s_rv_v.add_parser("brief", help="write verify brief")
    _add_opt_id(p_vv_b)
    p_vv_b.add_argument("--cases", default="", help="comma-separated Done case numbers")
    p_vv_b.add_argument("--note", help="optional extra context or incremental verification note")
    _add_json(p_vv_b)
    p_vv_b.set_defaults(handler=build_review.cmd_review_verify_brief)

    p_vv_r = s_rv_v.add_parser("result", help="record verify outcome for a Done case (requires --cycle and --head)")
    _add_opt_id(p_vv_r)
    p_vv_r.add_argument("--cycle", type=int, required=True)
    p_vv_r.add_argument("--head", required=True)
    p_vv_r.add_argument("--case", type=int, required=True)
    p_vv_r.add_argument("--outcome", required=True, choices=VERIFY_OUTCOMES)
    p_vv_r.add_argument("--capture", help="path to capture/screenshot file (verified on disk)")
    p_vv_r.add_argument("--detail", help="detail (required for failed/not-reached)")
    p_vv_r.add_argument("--width", type=int)
    _add_json(p_vv_r)
    p_vv_r.set_defaults(handler=build_review.cmd_review_verify_result)

    p_vv_br = s_rv_v.add_parser("browser", help="invoke tab.mjs browser automation helper")
    p_vv_br.add_argument("browser_args", nargs=argparse.REMAINDER)
    p_vv_br.set_defaults(handler=build_review.cmd_review_verify_browser)

    p_rv_fx = s_rv.add_parser("fix", help="bounded fix loop inside verification cycle")
    s_rv_fx = p_rv_fx.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_fx_s = s_rv_fx.add_parser("start", help="open a fix for open defects/failures")
    _add_opt_id(p_fx_s)
    _add_json(p_fx_s)
    p_fx_s.set_defaults(handler=build_review.cmd_review_fix_start)

    p_fx_b = s_rv_fx.add_parser("brief", help="write fix brief")
    _add_opt_id(p_fx_b)
    _add_json(p_fx_b)
    p_fx_b.set_defaults(handler=build_review.cmd_review_fix_brief)

    p_fx_r = s_rv_fx.add_parser("report", help="record fix report")
    _add_opt_id(p_fx_r)
    p_fx_r.add_argument("--became", required=True)
    p_fx_r.add_argument("--commit", action="append", default=[])
    _add_json(p_fx_r)
    p_fx_r.set_defaults(handler=build_review.cmd_review_fix_report)

    p_fx_d = s_rv_fx.add_parser("done", help="close fix")
    _add_opt_id(p_fx_d)
    _add_json(p_fx_d)
    p_fx_d.set_defaults(handler=build_review.cmd_review_fix_done)

    p_rv_gd = s_rv.add_parser("guide", help="print review & gate guide")
    p_rv_gd.set_defaults(handler=build_review.cmd_review_guide)

    # Stage 7: judge {brief|answer|verdict|land|guide}
    p_jd = top.add_parser("judge", help="Stage 7: fresh primary judge verdicts and hybrid land")
    s_jd = p_jd.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_jd_b = s_jd.add_parser("brief", help="write read-only judge brief")
    _add_opt_id(p_jd_b)
    p_jd_b.add_argument("--note", help="optional E2E exception note")
    _add_json(p_jd_b)
    p_jd_b.set_defaults(handler=judge_finish.cmd_judge_brief)

    p_jd_a = s_jd.add_parser("answer", help="explicitly record human answer to a pending judge question")
    _add_opt_id(p_jd_a)
    p_jd_a.add_argument("--text", required=True, help="human's answer")
    p_jd_a.add_argument("--run", action="store_true", help="immediately resume autonomous execution after recording the answer")
    p_jd_a.add_argument("--detach", action="store_true", help="with --run, return after a confirmed start or immediate outcome (requires local hc)")
    p_jd_a.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_jd_a)
    p_jd_a.set_defaults(handler=judge_finish.cmd_judge_answer)

    p_jd_v = s_jd.add_parser("verdict", help="record judge verdict")
    s_jd_v = p_jd_v.add_subparsers(dest="l3", metavar="KIND", required=True)

    def _add_common_verdict_flags(vp: argparse.ArgumentParser) -> None:
        _add_opt_id(vp)
        vp.add_argument("--report", required=True, help="judge assessment")
        vp.add_argument("--predicted", choices=("pass", "round"), help="required on first substantive verdict")
        vp.add_argument("--engine", help="judge model/engine name (required on first substantive verdict)")
        vp.add_argument("--decide", nargs=3, action="append", metavar=("ID", "ACTION", "REASON"))
        vp.add_argument("--evidence-note", help="optional E2E exception justification")
        _add_json(vp)

    p_vp = s_jd_v.add_parser("pass", help="pass verification and open land")
    _add_common_verdict_flags(p_vp)
    p_vp.set_defaults(handler=lambda a: judge_finish.cmd_judge_verdict(a, kind="pass"))

    p_vr = s_jd_v.add_parser("round", help="request a feedback round (optionally also asking a human --question)")
    _add_common_verdict_flags(p_vr)
    p_vr.add_argument("--note", nargs=2, action="append", required=True, metavar=("TEXT", "CAUSE"))
    p_vr.add_argument("--question", help="optional product question preserved independently across the round")
    p_vr.set_defaults(handler=lambda a: judge_finish.cmd_judge_verdict(a, kind="round"))

    p_vq = s_jd_v.add_parser("question", help="ask the human a product question")
    _add_common_verdict_flags(p_vq)
    p_vq.add_argument("--question", required=True, help="question for the human")
    p_vq.set_defaults(handler=lambda a: judge_finish.cmd_judge_verdict(a, kind="question"))

    p_ve = s_jd_v.add_parser("evidence-owed", help="request missing reviewer or verify evidence")
    _add_opt_id(p_ve)
    p_ve.add_argument("--owed", required=True, choices=("reviewer", "verify"))
    p_ve.add_argument("--case", type=int, action="append", default=[])
    p_ve.add_argument("--report", required=True)
    _add_json(p_ve)
    p_ve.set_defaults(handler=lambda a: judge_finish.cmd_judge_verdict(a, kind="evidence-owed"))

    p_jd_l = s_jd.add_parser("land", help="back up the judged commit, prepare and record history, then verify the tree")
    s_jd_l = p_jd_l.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_lb = s_jd_l.add_parser("backup", help="create backup/<branch>-N and record checked tree_id")
    _add_opt_id(p_lb)
    _add_json(p_lb)
    p_lb.set_defaults(handler=judge_finish.cmd_judge_land_backup)

    p_lrec = s_jd_l.add_parser(
        "record",
        help="record reviewable history against the judged backup",
        description="Bind the judged backup to the clean task branch HEAD after preparing history. "
                    "Both verify and accept-diff require this record for the current HEAD.",
    )
    _add_opt_id(p_lrec)
    p_lrec.add_argument("--head", required=True, help="resulting commit on the task branch")
    p_lrec.add_argument("--summary", help="required explanation for split or retained multi-commit history")
    p_lrec.add_argument("--backup", help="expected backup branch")
    _add_json(p_lrec)
    p_lrec.set_defaults(handler=judge_finish.cmd_judge_land_record)

    p_lv = s_jd_l.add_parser("verify", help="verify the recorded HEAD tree against the backup and open human-gate")
    _add_opt_id(p_lv)
    _add_json(p_lv)
    p_lv.set_defaults(handler=judge_finish.cmd_judge_land_verify)

    p_la = s_jd_l.add_parser("accept-diff", help="accept a recorded landing's tree difference with a reason for Human Gate")
    _add_opt_id(p_la)
    p_la.add_argument("--note", required=True, help="why the tree diff is acceptable")
    _add_json(p_la)
    p_la.set_defaults(handler=judge_finish.cmd_judge_land_accept_diff)

    p_lr = s_jd_l.add_parser("revert", help="reset branch to backup/<branch>-N (only in judge/human-gate)")
    _add_opt_id(p_lr)
    p_lr.add_argument("--force", action="store_true", help="discard uncommitted worktree changes before resetting")
    _add_json(p_lr)
    p_lr.set_defaults(handler=judge_finish.cmd_judge_land_revert)

    p_jd_gd = s_jd.add_parser("guide", help="print judge & land guide")
    p_jd_gd.set_defaults(handler=judge_finish.cmd_judge_guide)

    # Stage 8: human-gate {page|note|accept|guide}
    p_hg = top.add_parser("human-gate", help="Stage 8: human review page, feedback notes, and acceptance")
    s_hg = p_hg.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_hg_p = s_hg.add_parser("page", help="publish or show human review guide")
    s_hg_p = p_hg_p.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_pw = s_hg_p.add_parser("write", help="publish human-gate review guide")
    _add_opt_id(p_pw)
    gg = p_pw.add_mutually_exclusive_group(required=True)
    gg.add_argument("--guide", help="inline review guide Markdown")
    gg.add_argument("--guide-file", help="path to review guide Markdown file")
    p_pw.add_argument("--message", help="merge/PR title (required for no-ff and merge-request)")
    _add_json(p_pw)
    p_pw.set_defaults(handler=judge_finish.cmd_human_gate_page_write)

    p_ps = s_hg_p.add_parser("show", help="display the published human-gate review guide")
    _add_opt_id(p_ps)
    _add_json(p_ps)
    p_ps.set_defaults(handler=judge_finish.cmd_human_gate_page_show)

    p_hg_n = s_hg.add_parser("note", help="manage human feedback notes")
    s_hg_n = p_hg_n.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_na = s_hg_n.add_parser("add", help="add a feedback note")
    _add_opt_id(p_na)
    p_na.add_argument("--text", required=True)
    p_na.add_argument("--cause", required=True, choices=NOTE_CAUSES)
    _add_json(p_na)
    p_na.set_defaults(handler=judge_finish.cmd_human_gate_note_add)

    p_ne = s_hg_n.add_parser("edit", help="edit an open note or tag its --source")
    p_ne.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ne)
    p_ne.add_argument("--text")
    p_ne.add_argument("--cause", choices=NOTE_CAUSES)
    p_ne.add_argument("--source", help="root-cause phase tag (e.g. P1 or missed)")
    _add_json(p_ne)
    p_ne.set_defaults(handler=judge_finish.cmd_human_gate_note_edit)

    p_nd = s_hg_n.add_parser("drop", help="drop an open human note")
    p_nd.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_nd)
    _add_json(p_nd)
    p_nd.set_defaults(handler=judge_finish.cmd_human_gate_note_drop)

    p_hg_ac = s_hg.add_parser("accept", help="record explicit human acceptance and open Stage 9 (`finish`)")
    _add_opt_id(p_hg_ac)
    p_hg_ac.add_argument("--by", required=True)
    p_hg_ac.add_argument("--words", required=True)
    p_hg_ac.add_argument("--page-revision", help="reviewed revision from `runweld human-gate page show [TASK_ID] --json` (refuses on mismatch)")
    _add_json(p_hg_ac)
    p_hg_ac.set_defaults(handler=judge_finish.cmd_human_gate_accept)

    p_hg_gd = s_hg.add_parser("guide", help="print human-gate & rounds guide")
    p_hg_gd.set_defaults(handler=judge_finish.cmd_human_gate_guide)

    # Stage 9: finish {apply|link|confirm|cleanup|guide}
    p_fn = top.add_parser("finish", help="Stage 9: merge / PR integration and worktree cleanup")
    s_fn = p_fn.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_fn_a = s_fn.add_parser("apply", help="perform local merge (ff-only/no-ff) or show PR instructions")
    _add_opt_id(p_fn_a)
    _add_json(p_fn_a)
    p_fn_a.set_defaults(handler=judge_finish.cmd_finish_apply)

    p_fn_l = s_fn.add_parser("link", help="record the opened PR/MR URL")
    p_fn_l.add_argument("url", metavar="URL")
    _add_opt_id(p_fn_l)
    _add_json(p_fn_l)
    p_fn_l.set_defaults(handler=judge_finish.cmd_finish_link)

    p_fn_c = s_fn.add_parser("confirm", help="confirm external PR/MR merged and clean up worktree")
    _add_opt_id(p_fn_c)
    _add_json(p_fn_c)
    p_fn_c.set_defaults(handler=judge_finish.cmd_finish_confirm)

    p_fn_cl = s_fn.add_parser("cleanup", help="retry worktree cleanup after removing unknown ignored files")
    _add_opt_id(p_fn_cl)
    _add_json(p_fn_cl)
    p_fn_cl.set_defaults(handler=judge_finish.cmd_finish_cleanup)

    p_fn_gd = s_fn.add_parser("guide", help="print finish guide")
    p_fn_gd.set_defaults(handler=judge_finish.cmd_finish_guide)

    return root
