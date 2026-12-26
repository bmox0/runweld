"""Parser for base commands and the eight workflow stages."""

from __future__ import annotations

import argparse
import importlib
from typing import Any, Callable

from runweld import __version__
from runweld.cli.help import TreeParser, cmd_help
from runweld.core.inbox import INBOX_ALLOWED_FIELDS, INBOX_ATTACHMENT_MODES
from runweld.core.schema import FINISH_MODES, MAX_TASK_TITLE_CHARS, NAMED_AGENT_ROLES, WORKSPACE_MODES
from runweld.workflow.dispatch import register_stage_subparsers


def _lazy(module_name: str, attr_name: str) -> Callable[[Any], int]:
    def _handler(args: Any) -> int:
        mod = importlib.import_module(module_name)
        fn = getattr(mod, attr_name)
        return int(fn(args) or 0)

    _handler.__name__ = attr_name
    _handler._lazy_target = (module_name, attr_name)  # type: ignore[attr-defined]
    return _handler


def _lazy_cli_handler(workflow_fn: Callable[[Any], Any]) -> Callable[[Any], int]:
    def _wrapped(args: Any) -> int:
        from runweld.cli.common import emit_workflow_result

        return emit_workflow_result(workflow_fn(args), as_json=bool(getattr(args, "json", False)))

    _wrapped.__name__ = getattr(workflow_fn, "__name__", "_wrapped")
    _wrapped.__doc__ = getattr(workflow_fn, "__doc__", None)
    lazy_target = getattr(workflow_fn, "_lazy_target", None)
    if lazy_target is not None:
        _wrapped._lazy_target = lazy_target  # type: ignore[attr-defined]
    return _wrapped


def _add_json(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON")


def _add_project_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-f", "--factory", help="factory name (disambiguates project slug)")
    p.add_argument("-p", "--project", help="project slug or <factory>/<slug> (auto-detected from cwd)")


def _add_opt_id(p: argparse.ArgumentParser) -> None:
    p.add_argument("id", nargs="?", metavar="TASK_ID", help="task ID (or <project>/<task_id>; auto-detected in worktree)")
    _add_project_flags(p)


def _add_role_executor_flags(p: argparse.ArgumentParser) -> None:
    for role in NAMED_AGENT_ROLES:
        p.add_argument(f"--{role}-provider", help=f"{role} executor provider name")
        p.add_argument(f"--{role}-model", help=f"{role} executor model name")
        g = p.add_mutually_exclusive_group()
        g.add_argument(f"--{role}-effort", help=f"optional {role} effort level")
        g.add_argument(f"--no-{role}-effort", action="store_true", help=f"clear {role} effort")


def _add_tier_flags(p: argparse.ArgumentParser, *, required: bool = False) -> None:
    for tier, roles in (("primary", "Planner, Judge, and Reviewer Full"), ("secondary", "all other assignments")):
        p.add_argument(f"--{tier}", metavar="MODEL", required=required, help=f"model for {roles}")
        p.add_argument(f"--{tier}-provider", required=required, help=f"{tier} executor provider name")
        p.add_argument(f"--{tier}-effort", help=f"optional {tier} effort level")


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
      factory.toml                     # executor profiles & cleanup settings
      shared/lessons.md                # shared lessons for all projects
      projects/<slug>/project.toml     # remote, checks, runtime, finish, executor overrides
      projects/<slug>/AGENTS.md        # project agent instructions (zero target-repo footprint)
      projects/<slug>/lessons.md       # accumulated lessons for this project

Examples:
  runweld factory root                                      # inspect unified factories directory
  runweld factory root ~/Documents/Runweld                  # optional custom directory for factories
  runweld factory init personal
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
    p_fac_root.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_root"))

    p_fac_init = s_fac.add_parser("init", help="initialize a factory repository (default: <factories_root>/<name>) and register it")
    p_fac_init.add_argument("name", metavar="NAME", help="lowercase factory name (e.g. work, personal)")
    p_fac_init.add_argument("path", nargs="?", metavar="PATH", help="optional custom path (defaults to <factories_root>/<name>)")
    p_fac_init.add_argument("--git", action="store_true", help="initialize a Git repository inside the factory directory")
    p_fac_init.add_argument("--remote", metavar="URL", help="optional Git remote URL (implies --git and configures origin)")
    _add_json(p_fac_init)
    p_fac_init.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_init"))

    p_fac_clone = s_fac.add_parser("clone", help="clone a remote git factory repo into <factories_root>/<name> and register it")
    p_fac_clone.add_argument("name", metavar="NAME", help="lowercase factory name (e.g. work, personal)")
    p_fac_clone.add_argument("url", metavar="URL", help="Git URL (or path) of the factory repository to clone")
    p_fac_clone.add_argument("path", nargs="?", metavar="PATH", help="optional custom path (defaults to <factories_root>/<name>)")
    p_fac_clone.add_argument("--branch", help="optional Git branch or tag to check out")
    _add_json(p_fac_clone)
    p_fac_clone.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_clone"))

    p_fac_add = s_fac.add_parser("add", help="register an existing factory repository clone on this machine")
    p_fac_add.add_argument("name", metavar="NAME", help="lowercase factory name")
    p_fac_add.add_argument("path", metavar="PATH", help="path to existing factory repo containing factory.toml")
    _add_json(p_fac_add)
    p_fac_add.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_add"))

    p_fac_list = s_fac.add_parser("list", help="list registered factories")
    _add_json(p_fac_list)
    p_fac_list.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_list"))

    p_fac_show = s_fac.add_parser("show", help="show factory config and projects")
    p_fac_show.add_argument("name", nargs="?", metavar="NAME", help="factory name (optional if only one registered)")
    _add_json(p_fac_show)
    p_fac_show.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_show"))

    p_fac_rm = s_fac.add_parser("remove", help="unregister a factory on this machine (keeps repo files on disk)")
    p_fac_rm.add_argument("name", metavar="NAME", help="factory name to unregister")
    p_fac_rm.add_argument("--force", action="store_true", help="also unlink all projects belonging to this factory")
    _add_json(p_fac_rm)
    p_fac_rm.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_factory_remove"))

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
    p_prj_onb.add_argument("--profile", help="executor profile name from factory.toml")
    _add_role_executor_flags(p_prj_onb)
    p_prj_onb.add_argument("--capability", action="append", metavar="NAME=INSTRUCTIONS", help="optional project recipe (repeatable)")
    p_prj_onb.add_argument("--phase-check", action="append", help="candidate for a phase-local check (repeatable)")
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
    p_prj_onb.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_onboard"))

    p_prj_link = s_prj.add_parser("link", help="link current Git checkout to an existing project.toml in a factory")
    p_prj_link.add_argument("-f", "--factory", help="factory name")
    p_prj_link.add_argument("--slug", help="project slug (auto-matched by git remote or repo name if omitted)")
    _add_json(p_prj_link)
    p_prj_link.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_link"))

    p_prj_unlink = s_prj.add_parser("unlink", help="unlink a project checkout from this machine (keeps factory files)")
    p_prj_unlink.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_unlink.add_argument("-f", "--factory", help="factory name")
    _add_json(p_prj_unlink)
    p_prj_unlink.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_unlink"))

    p_prj_list = s_prj.add_parser("list", help="list linked projects across factories")
    p_prj_list.add_argument("-f", "--factory", help="filter by factory name")
    _add_json(p_prj_list)
    p_prj_list.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_list"))

    p_prj_show = s_prj.add_parser("show", help="show merged project config and factory knowledge paths")
    p_prj_show.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_show.add_argument("-f", "--factory", help="factory name")
    _add_json(p_prj_show)
    p_prj_show.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_show"))

    p_prj_schema = s_prj.add_parser(
        "schema",
        help="show complete schema, env vars, inheritance, and field semantics for factory.toml, project.toml, and run.toml",
    )
    _add_json(p_prj_schema)
    p_prj_schema.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_schema"))

    p_prj_val = s_prj.add_parser(
        "validate",
        help="validate effective project configuration, AGENTS.md, env_files, checks, runtime, and finish settings",
    )
    p_prj_val.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_val.add_argument("-f", "--factory", help="factory name")
    _add_json(p_prj_val)
    p_prj_val.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_validate"))

    p_prj_sec = s_prj.add_parser("secrets", help="inspect or initialize machine-local test credentials file (mode 0600)")
    p_prj_sec.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug or <factory>/<slug> (default: cwd)")
    p_prj_sec.add_argument("-f", "--factory", help="factory name")
    p_prj_sec.add_argument("--init", action="store_true", help="create a 0600 template file if missing")
    _add_json(p_prj_sec)
    p_prj_sec.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_secrets"))

    p_prj_lsn = s_prj.add_parser("lesson", help="record or view institutional lessons in factory repo")
    s_prj_lsn = p_prj_lsn.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_lsn_add = s_prj_lsn.add_parser("add", help="append a lesson to project or shared factory lessons.md")
    p_lsn_add.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug (default: cwd)")
    p_lsn_add.add_argument("-f", "--factory", help="factory name")
    p_lsn_add.add_argument("--text", required=True, help="lesson description")
    p_lsn_add.add_argument("--role", default="all", help="target role (all, implementer, reviewer, judge, planner)")
    p_lsn_add.add_argument("--shared", action="store_true", help="record in factory-wide shared/lessons.md")
    _add_json(p_lsn_add)
    p_lsn_add.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_lesson_add"))

    p_lsn_list = s_prj_lsn.add_parser("list", help="print project and shared factory lessons")
    p_lsn_list.add_argument("slug", nargs="?", metavar="PROJECT", help="project slug (default: cwd)")
    p_lsn_list.add_argument("-f", "--factory", help="factory name")
    _add_json(p_lsn_list)
    p_lsn_list.set_defaults(handler=_lazy("runweld.cli.commands.factory", "cmd_project_lesson_list"))

    # 4. next
    p_next = top.add_parser("next", help="show current stage, next actions, and progressive instructions")
    _add_opt_id(p_next)
    p_next.add_argument("--details", action="store_true", help="include project knowledge and verbatim stage instructions")
    _add_json(p_next)
    p_next.set_defaults(handler=_lazy("runweld.cli.commands.next", "cmd_next"))

    # 5. task {start|list|status|title|setup|path|config|executors|cancel}
    p_task = top.add_parser("task", help="manage isolated tasks, run configs, executors, and external worktrees")
    s_task = p_task.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_ts = s_task.add_parser("start", help="create a new task with its own branch, external worktree, and state")
    p_ts.add_argument("id", metavar="TASK_ID", help="lowercase task slug (e.g. report-search)")
    _add_project_flags(p_ts)
    p_ts.add_argument("--goal", required=True, help="clear description of what the task achieves")
    p_ts.add_argument("--title", default=None, help=f"optional short single-line task title (<= {MAX_TASK_TITLE_CHARS} chars; derived from --goal when omitted)")
    p_ts.add_argument("--bug", action="store_true", help="start as a bug-reproduction task (`clarify bug`)")
    p_ts.add_argument("--base", help="base Git commit/ref (default: HEAD)")
    p_ts.add_argument("--workspace", choices=WORKSPACE_MODES, help="workspace isolation mode (worktree|branch)")
    p_ts.add_argument("--finish-how", choices=FINISH_MODES, help="override finish strategy")
    p_ts.add_argument("--finish-target", help="override target branch")
    p_ts.add_argument("--delete-backups", action=argparse.BooleanOptionalAction, default=None)
    p_ts.add_argument("--delete-branch", action=argparse.BooleanOptionalAction, default=None)
    p_ts.add_argument("--profile", default=None, help="Executor profile name from factory.toml")
    _add_tier_flags(p_ts)
    p_ts.add_argument("--auto", action="store_true", help="immediately invoke the engine router after creating the task")
    p_ts.add_argument("--detach", action="store_true", help="with --auto, return after a confirmed start or immediate outcome")
    p_ts.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_role_executor_flags(p_ts)
    _add_json(p_ts)
    p_ts.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_start"))

    p_tl = s_task.add_parser("list", help="list active tasks (global outside a repo, project-scoped inside one)")
    _add_project_flags(p_tl)
    p_tl.add_argument("--all", action="store_true", help="include completed, cancelled, and merged tasks")
    p_tl.add_argument("--all-projects", action="store_true", help="list across all projects even when inside a repo")
    _add_json(p_tl)
    p_tl.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_list"))

    p_tst = s_task.add_parser("status", help="show detailed state for a task")
    _add_opt_id(p_tst)
    p_tst.add_argument("--details", action="store_true", help="show phases and breakdown")
    p_tst.add_argument("--wait", metavar="REQUEST_ID", help="wait for one detached run and return its final result")
    _add_json(p_tst)
    p_tst.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_status"))

    p_tt = s_task.add_parser("title", help="set or refine the short single-line task title (clarify/prototype/plan)")
    _add_opt_id(p_tt)
    p_tt.add_argument("--title", required=True, help=f"short single-line task title (<= {MAX_TASK_TITLE_CHARS} chars)")
    _add_json(p_tt)
    p_tt.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_title"))

    p_tsu = s_task.add_parser("setup", help="preview or execute worktree setup")
    _add_opt_id(p_tsu)
    p_tsu.add_argument("--preview", action="store_true", help="show setup environment without running")
    _add_json(p_tsu)
    p_tsu.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_setup"))

    p_tp = s_task.add_parser("path", help="print path to task dir or artifact subdir")
    _add_opt_id(p_tp)
    p_tp.add_argument("area", nargs="?", help="optional subdirectory name")
    p_tp.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_path"))

    p_tcfg = s_task.add_parser("config", help="inspect and validate run configuration or select draft executors")
    s_tcfg = p_tcfg.add_subparsers(dest="action", metavar="ACTION", required=True)
    for act in ("show", "check"):
        p_tcfga = s_tcfg.add_parser(act, help=f"{act} task or project run configuration")
        _add_opt_id(p_tcfga)
        _add_json(p_tcfga)
        p_tcfga.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_config"))
    p_select = s_tcfg.add_parser("select", help="accept the reviewed executor selection from a draft task")
    _add_opt_id(p_select)
    p_select.add_argument("--revision", required=True, help="executor revision shown by task config show")
    _add_json(p_select)
    p_select.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_config_select"))
    p_reset = s_tcfg.add_parser("reset", help="restore tier inheritance for one role in a draft task")
    _add_opt_id(p_reset)
    p_reset.add_argument("--role", required=True, choices=NAMED_AGENT_ROLES)
    _add_json(p_reset)
    p_reset.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_config_reset"))

    p_tex = s_task.add_parser("executors", help="show resolved executor assignments")
    _add_opt_id(p_tex)
    _add_json(p_tex)
    p_tex.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_executors"))

    p_tc = s_task.add_parser("cancel", help="cancel an active task and preserve its history")
    _add_opt_id(p_tc)
    p_tc.add_argument("--by", required=True, help="person cancelling the task")
    p_tc.add_argument("--reason", required=True, help="reason for cancellation")
    _add_json(p_tc)
    p_tc.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_task_cancel"))

    # 6. profile {list|add|use}
    p_pr_top = top.add_parser("profile", help="manage named executor profiles in factory.toml")
    s_pr_top = p_pr_top.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_apr_l = s_pr_top.add_parser("list", help="list executor profiles defined in factory.toml")
    _add_project_flags(p_apr_l)
    _add_json(p_apr_l)
    p_apr_l.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_profile_list"))

    p_apr_a = s_pr_top.add_parser("add", help="add or update a named executor profile in factory.toml")
    p_apr_a.add_argument("name", metavar="NAME", help="lowercase profile slug (e.g. codex, claude)")
    p_apr_a.add_argument("-f", "--factory", help="factory name (auto-detected from cwd or single factory)")
    _add_tier_flags(p_apr_a, required=True)
    _add_json(p_apr_a)
    p_apr_a.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_profile_add"))

    p_apr_u = s_pr_top.add_parser(
        "use",
        help="apply an executor profile to a task or project",
    )
    p_apr_u.add_argument("name", metavar="NAME", help="executor profile name from factory.toml")
    p_apr_u.add_argument("id", nargs="?", metavar="TASK_ID", help="task ID (or <project>/<task_id>; auto-detected in worktree)")
    p_apr_u.add_argument("-f", "--factory", help="factory name (disambiguates project slug)")
    p_apr_u.add_argument(
        "-p",
        "--project",
        nargs="?",
        const="",
        metavar="PROJECT",
        help="project selector, or bare `--project` to update the current project",
    )
    p_apr_u.add_argument("--revision", help="expected executor selection revision from `runweld next`")
    _add_json(p_apr_u)
    p_apr_u.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_profile_use"))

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
    p_ui.set_defaults(handler=_lazy("runweld.ui.server", "cmd_ui"), ui_action=None)
    s_ui = p_ui.add_subparsers(dest="ui_action", metavar="ACTION", required=False)

    p_ui_st = s_ui.add_parser("start", help="start the global UI daemon in the background")
    p_ui_st.add_argument("--port", type=int, help="local loopback port (default: 7340)")
    _add_json(p_ui_st)
    p_ui_st.set_defaults(handler=_lazy("runweld.ui.server", "cmd_ui"))

    p_ui_sp = s_ui.add_parser("stop", help="stop the running global UI daemon")
    _add_json(p_ui_sp)
    p_ui_sp.set_defaults(handler=_lazy("runweld.ui.server", "cmd_ui"))

    p_ui_su = s_ui.add_parser("status", help="show global UI daemon status")
    _add_json(p_ui_su)
    p_ui_su.set_defaults(handler=_lazy("runweld.ui.server", "cmd_ui"))

    p_ui_sv = s_ui.add_parser("serve", help="run the global UI HTTP server in the foreground")
    p_ui_sv.add_argument("--port", type=int, help="local loopback port (default: 7340; pass 0 for ephemeral)")
    p_ui_sv.set_defaults(handler=_lazy("runweld.ui.server", "cmd_ui"))

    p_ui_op = s_ui.add_parser("open", help="open the global UI (optionally focused on a project/task)")
    _add_opt_id(p_ui_op)
    p_ui_op.add_argument("--port", type=int, help="local loopback port (default: 7340)")
    p_ui_op.add_argument("--no-open", action="store_true", help="print URL without opening browser")
    _add_json(p_ui_op)
    p_ui_op.set_defaults(handler=_lazy("runweld.ui.server", "cmd_ui"))

    # 8. run (autonomous engine across the full task lifecycle until the next human gate)
    p_run = top.add_parser(
        "run",
        help="drive autonomous work to the next checkpoint or blocker",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Foreground and detached runs require local herdr-core (hc), auto-started on clean runs when installed. "
                    "The execution daemon starts automatically. Closing the client leaves work running.",
        epilog="Inspect an interrupted step with `runweld task status [TASK_ID] --details` and\n"
               "`runweld next [TASK_ID] --details`. Check the log and worktree before acknowledging\n"
               "needs_inspection. Approvals, live workers and round limits still guard resumption.\n\n"
               "Grant the pending round with a multiline comment:\n"
               "  runweld run TASK_ID --grant-round --owner-comment 'Keep the public API.\n"
               "  Include the empty-input case.'\n"
               "See the numbered round in `runweld task status TASK_ID --json`.\n"
               "A later or superseding round-limit decision requires a fresh grant.",
    )
    _add_opt_id(p_run)
    p_run.add_argument("--max-parallel", type=int, default=3, help="maximum concurrent phases in build (default: 3)")
    p_run.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    p_run.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome")
    p_run.add_argument("--prep", action="store_true", help="drive reactive preparation (hot Planner + parallel Scouts + Prototyper) in clarify/prototype/plan")
    p_run.add_argument("--message", default=None, help="send a verbatim human reply or direction to the reactive Planner in clarify/prototype/plan")
    p_run.add_argument("--grant-round", action="store_true", help="with human consent, grant one more judge round at max_auto_rounds")
    p_run.add_argument("--owner-comment", metavar="TEXT", help="verbatim multiline owner feedback for the pending --grant-round decision")
    p_run.add_argument("--clear-blocker", action="store_true", help="acknowledge an inspected interruption or clear a resolved non-round build blocker and resume")
    _add_json(p_run)
    p_run.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_run"))

    # 8b. stop (safely stop a live running task without cancelling it)
    p_stop = top.add_parser(
        "stop",
        help="stop only the selected task's run and workers",
        description="Stop this task's run and workers without cancelling the task. "
                    "A confirmed stop persists across daemon restarts until you explicitly resume with `runweld run [TASK_ID]`.",
    )
    _add_opt_id(p_stop)
    _add_json(p_stop)
    p_stop.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_stop"))

    p_daemon = top.add_parser(
        "daemon",
        help="manage the local execution daemon",
        description="One execution daemon per RUNWELD_STATE_DIR coordinates authorized runs independently of the UI.",
    )
    s_daemon = p_daemon.add_subparsers(dest="l2", metavar="ACTION", required=True)
    for action, help_text in (
        ("start", "start the daemon and reconcile authorized runs across tasks"),
        ("stop", "stop coordination while live hc workers continue. Use `runweld stop [TASK_ID]` to stop a task"),
        ("status", "show daemon status, log path, Inbox outbox counts, and pending notifications with causes and next actions"),
    ):
        p_daemon_action = s_daemon.add_parser(action, help=help_text, description=help_text)
        _add_json(p_daemon_action)
        p_daemon_action.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_daemon"))

    p_resources = top.add_parser(
        "resources",
        help="inspect or configure local agent and check limits",
        description="Limits apply across the current RUNWELD_STATE_DIR and are read from local/resources.toml without restarting.",
    )
    s_resources = p_resources.add_subparsers(dest="l2", metavar="ACTION", required=True)
    p_resources_show = s_resources.add_parser("show", help="show effective agent and check limits (defaults: 2 and 1)")
    _add_json(p_resources_show)
    p_resources_show.set_defaults(handler=_lazy("runweld.cli.commands.resources", "cmd_resources"))

    p_resources_set = s_resources.add_parser(
        "set",
        help="update one or both limits",
        description="Supply --agents, --checks, or both. Each limit must be a positive integer.",
    )
    p_resources_set.add_argument("--agents", type=int, metavar="N", help="maximum concurrent agents")
    p_resources_set.add_argument("--checks", type=int, metavar="N", help="maximum concurrent engine checks")
    _add_json(p_resources_set)
    p_resources_set.set_defaults(handler=_lazy("runweld.cli.commands.resources", "cmd_resources"))

    # 9. inbox {connect|disconnect|configure|status|test|sync|disable|schema}
    p_inb = top.add_parser(
        "inbox",
        help="connect this Mac or configure opt-in one-way Runweld Inbox publication",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  runweld inbox connect --url https://inbox.example.com --code 123456 --label "Mac Mini"
  runweld inbox status --json
  runweld inbox test --json
  runweld inbox sync --json
  runweld inbox disconnect --json
  runweld inbox schema --json
  printf '%s' "$INBOX_TOKEN" | runweld inbox configure -f personal --url https://inbox.example.com --recipient alex --token-stdin
  runweld inbox disable -p personal/my-project""",
    )
    s_inb = p_inb.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_inb_conn = s_inb.add_parser("connect", help="pair this Mac with a Runweld Inbox server (enables all factories by default)")
    p_inb_conn.add_argument("--url", required=True, help="Inbox base URL (https:// required outside loopback)")
    code_g = p_inb_conn.add_mutually_exclusive_group()
    code_g.add_argument("--code", help="one-time 6-digit Server Connect Code from `runweld-inbox host code`")
    code_g.add_argument("--code-stdin", action="store_true", help="read the Server Connect Code from stdin")
    code_g.add_argument("--code-env", metavar="VAR", help="read the Server Connect Code from environment variable VAR")
    p_inb_conn.add_argument("--label", help="human-friendly label for this Mac (default: hostname)")
    p_inb_conn.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds (default: 8.0)")
    _add_json(p_inb_conn)
    p_inb_conn.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_connect"))

    p_inb_disc = s_inb.add_parser("disconnect", help="disconnect this Mac from Runweld Inbox and remove 0600 local/inbox.toml")
    p_inb_disc.add_argument("--no-remote", action="store_true", help="skip best-effort remote POST /v1/hosts/disconnect revocation")
    p_inb_disc.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds (default: 8.0)")
    _add_json(p_inb_disc)
    p_inb_disc.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_disconnect"))

    p_inb_cfg = s_inb.add_parser("configure", help="configure portable [inbox] policy in factory.toml and optional 0600 local bearer token")
    p_inb_cfg.add_argument("-f", "--factory", help="factory name (auto-detected from cwd or single factory)")
    p_inb_cfg.add_argument("--url", help="Inbox base URL (https:// required outside loopback)")
    p_inb_cfg.add_argument("--recipient", help="Inbox recipient identifier")
    p_inb_cfg.add_argument(
        "--fields",
        action="append",
        help=f"allowlisted Session fields (comma-separated or repeatable; allowed: {', '.join(INBOX_ALLOWED_FIELDS)})",
    )
    p_inb_cfg.add_argument("--attachments", choices=INBOX_ATTACHMENT_MODES, help="Final Report screenshot mode (inline|none)")
    p_inb_cfg.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=None, help="enable or disable factory Inbox publication")
    tok_g = p_inb_cfg.add_mutually_exclusive_group()
    tok_g.add_argument("--token-stdin", action="store_true", help="read bearer token from stdin and store in 0600 local/<factory>/inbox.toml")
    tok_g.add_argument("--token-env", metavar="VAR", help="read bearer token from environment variable VAR and store in 0600 local/<factory>/inbox.toml")
    _add_json(p_inb_cfg)
    p_inb_cfg.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_configure"))

    p_inb_st = s_inb.add_parser("status", help="show effective Inbox policy, opted-out projects, token presence, outbox counts, and recent errors")
    p_inb_st.add_argument("-f", "--factory", help="filter by factory name")
    _add_json(p_inb_st)
    p_inb_st.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_status"))

    p_inb_tst = s_inb.add_parser("test", help="probe GET /v1/ingest/ping without mutating tasks or creating letters")
    p_inb_tst.add_argument("-f", "--factory", help="factory name (auto-detected from cwd or single factory)")
    p_inb_tst.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds (default: 8.0)")
    _add_json(p_inb_tst)
    p_inb_tst.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_test"))

    p_inb_sync = s_inb.add_parser("sync", help="enqueue and synchronously flush Inbox updates for selected tasks")
    _add_opt_id(p_inb_sync)
    p_inb_sync.add_argument("--timeout", type=float, default=None, help="per-request HTTP timeout in seconds (default: 8.0)")
    p_inb_sync.add_argument("--limit", type=int, default=200, help="maximum outbox items to flush (default: 200)")
    _add_json(p_inb_sync)
    p_inb_sync.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_sync"))

    p_inb_dis = s_inb.add_parser("disable", help="disable Inbox publication for a factory or opt out a single project (-p)")
    _add_project_flags(p_inb_dis)
    p_inb_dis.add_argument("--clear-token", action="store_true", help="also delete machine-local 0600 bearer token file (factory scope only)")
    _add_json(p_inb_dis)
    p_inb_dis.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_disable"))

    p_inb_sch = s_inb.add_parser("schema", help="print the offline Runweld Inbox Ingest v1 contract descriptor")
    _add_json(p_inb_sch)
    p_inb_sch.set_defaults(handler=_lazy("runweld.cli.commands.inbox", "cmd_inbox_schema"))

    # 10. tools (inspect, list models, and test installed CLI agent runners: agy, claude, codex, opencode)
    p_tools = top.add_parser(
        "tools",
        help="inspect, list models, and test installed CLI agent runners (agy, claude, codex, opencode)",
        description="Inspect, list models, and test installed CLI agent runners (agy, claude, codex, opencode).",
    )
    s_tools = p_tools.add_subparsers(dest="l2", metavar="ACTION", required=False)
    p_tools.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_tools_check"))
    _add_json(p_tools)

    p_tchk = s_tools.add_parser("check", help="probe git, registered CLI agent runners and the local hc server")
    _add_json(p_tchk)
    p_tchk.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_tools_check"))

    p_tmod = s_tools.add_parser("models", help="list available models and reasoning efforts for a CLI runner")
    p_tmod.add_argument("provider", help="runner name (agy|claude|codex|opencode)")
    p_tmod.add_argument("--refresh", action="store_true", help="query the runner for models (it may use a local cache)")
    _add_json(p_tmod)
    p_tmod.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_tools_models"))

    p_ttest = s_tools.add_parser("test", help="run a minimal read-only connection test against a runner")
    p_ttest.add_argument("provider", help="runner name (agy|claude|codex|opencode)")
    p_ttest.add_argument("--model", help="optional model identifier")
    p_ttest.add_argument("--effort", help="optional reasoning effort")
    _add_json(p_ttest)
    p_ttest.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_tools_test"))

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
    p_sk_i.set_defaults(handler=_lazy("runweld.cli.commands.skills", "cmd_skills_install"))

    p_sk_s = s_sk.add_parser("status", help="show installation status and version parity for all supported clients")
    p_sk_s.add_argument("--home", help="override home directory (useful for testing)")
    _add_json(p_sk_s)
    p_sk_s.set_defaults(handler=_lazy("runweld.cli.commands.skills", "cmd_skills_status"))

    p_sk_u = s_sk.add_parser("uninstall", help="remove the installed global `/runweld` skill from selected client directories")
    p_sk_u.add_argument(
        "--target",
        action="append",
        choices=("all", "agents", "codex", "claude", "agy", "opencode"),
        help="target client(s) to uninstall from (repeatable; default: all)",
    )
    p_sk_u.add_argument("--home", help="override home directory (useful for testing)")
    _add_json(p_sk_u)
    p_sk_u.set_defaults(handler=_lazy("runweld.cli.commands.skills", "cmd_skills_uninstall"))

    # 12. approve (checkpoint approval with deterministic handoff)
    p_app = top.add_parser(
        "approve",
        help="approve the current stage checkpoint (clarify/prototype/plan/human-gate) with automatic handoff",
    )
    _add_opt_id(p_app)
    p_app.add_argument("--by", default="Human", help="approving human (default: Human)")
    p_app.add_argument("--words", default="Approved", help="approval words (default: Approved)")
    p_app.add_argument("--revision", help="expected plan or acceptance-page revision hash (refuses on mismatch)")
    p_app.add_argument("--reason", help="summary fallback on `clarify`/`prototype`")
    p_app.add_argument("--artifact", help="artifact path (for `clarify bug` or `prototype`)")
    p_app.add_argument("--command", help="reproduction command (for `clarify bug`)")
    p_app.add_argument("--run", action="store_true", help="continue driving the next stage automatically (default behavior)")
    p_app.add_argument("--no-auto", action="store_true", help="record approval and open the next stage without dispatching workers")
    p_app.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome for autonomous work (requires local hc)")
    p_app.add_argument("--no-handoff", action="store_true", help="skip automatic handoff generation")
    p_app.add_argument("--max-parallel", type=int, default=3, help="maximum concurrent phases in build (default: 3)")
    p_app.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_app)
    p_app.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_approve"))

    # 12. skip (skip optional discovery stages)
    p_skip = top.add_parser("skip", help="skip the optional prototype stage")
    _add_opt_id(p_skip)
    p_skip.add_argument("--by", default="Human", help="human confirming the skip (default: Human)")
    p_skip.add_argument("--words", default=None, help="human's exact confirmation words (defaults to --reason)")
    p_skip.add_argument("--reason", default="Skipped", help="reason for skipping (default: Skipped)")
    p_skip.add_argument("--no-auto", action="store_true", help="record skip and open the next stage without dispatching workers")
    p_skip.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome for autonomous work (requires local hc)")
    p_skip.add_argument("--max-parallel", type=int, default=3, help="maximum concurrent phases in build (default: 3)")
    p_skip.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_skip)
    p_skip.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_skip"))

    # 14. handoff (write deterministic durable handoff.md from state or custom text/file)
    p_ho = top.add_parser("handoff", help="write durable `<task>/handoff.md` from task state (or custom `--text`/`--file`)")
    _add_opt_id(p_ho)
    ho_src = p_ho.add_mutually_exclusive_group()
    ho_src.add_argument("--text", help="custom Markdown handoff content")
    ho_src.add_argument("--file", help="path to custom Markdown handoff file")
    p_ho.add_argument("--summary", help="optional short handoff summary")
    _add_json(p_ho)
    p_ho.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_handoff"))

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
    p_prn.set_defaults(handler=_lazy("runweld.cli.commands.runtime_ops", "cmd_prune"))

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
    p_upd.set_defaults(handler=_lazy("runweld.cli.commands.base", "cmd_update"))

    # =========================================================================
    # 8 WORKFLOW STAGES: clarify, prototype, plan, build, review, judge, human-gate, finish
    # Plus OpenSpec helpers (`spec`)
    # =========================================================================
    register_stage_subparsers(
        top,
        wrap=_lazy_cli_handler,
        overrides={
            "plan.baseline.run": _lazy("runweld.cli.commands.runtime_ops", "cmd_plan_baseline_run"),
            "build.round.start": _lazy("runweld.cli.commands.build_review", "cmd_build_round_start"),
            "judge.answer": _lazy("runweld.cli.commands.judge_finish", "cmd_judge_answer"),
            "finish.apply": _lazy("runweld.cli.commands.judge_finish", "cmd_finish_apply"),
            "finish.confirm": _lazy("runweld.cli.commands.judge_finish", "cmd_finish_confirm"),
            "finish.report": _lazy("runweld.cli.commands.judge_finish", "cmd_finish_report"),
        },
    )

    return root
