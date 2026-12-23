"""Shared stage subparser registration and in-process workflow command dispatch (Layer 2)."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr
import importlib
from io import StringIO
from typing import Any, Callable

from runweld.core.baseline import FAULT_CATEGORIES
from runweld.core.fault_classifier import CHECK_CLASSIFICATIONS
from runweld.core.models import TaskRef
from runweld.core.schema import FINDING_KINDS, FINDING_SEVERITIES, NOTE_CAUSES, REVIEWER_SCOPES, VERIFY_OUTCOMES
from runweld.errors import RunweldError


def _lazy_workflow(module_name: str, attr_name: str, **fixed_kwargs: Any) -> Callable[[Any], Any]:
    full_module = f"runweld.workflow.{module_name}"

    def _handler(args: Any) -> Any:
        mod = importlib.import_module(full_module)
        fn = getattr(mod, attr_name)
        return fn(args, **fixed_kwargs) if fixed_kwargs else fn(args)

    _handler.__name__ = attr_name
    _handler._lazy_target = (full_module, attr_name)  # type: ignore[attr-defined]
    return _handler


def _add_json(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON")


def _add_project_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-f", "--factory", help="factory name (disambiguates project slug)")
    p.add_argument("-p", "--project", help="project slug or <factory>/<slug> (auto-detected from cwd)")


def _add_opt_id(p: argparse.ArgumentParser) -> None:
    p.add_argument("id", nargs="?", metavar="TASK_ID", help="task ID (or <project>/<task_id>; auto-detected in worktree)")
    _add_project_flags(p)


def register_stage_subparsers(
    top: Any,
    *,
    wrap: Callable[[Callable[[Any], Any]], Callable[[Any], int]] | None = None,
    overrides: dict[str, Callable[[Any], Any]] | None = None,
) -> None:
    """Register all 8 workflow stages (plus OpenSpec helpers) onto a top-level subparsers action."""

    def _bind(key: str, fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
        if overrides and key in overrides:
            return overrides[key]
        return wrap(fn) if wrap is not None else fn

    # =========================================================================
    # 8 WORKFLOW STAGES: clarify, prototype, plan, build, review, judge, human-gate, finish
    # Plus OpenSpec helpers (`spec`: list|show|start|check|apply|guide)
    # =========================================================================

    # Stage 1: clarify {start|save|done|bug|guide}
    p_cl = top.add_parser("clarify", help="Stage 1: feature interview or bug reproduction (`clarify bug`)")
    s_cl = p_cl.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_cl_s = s_cl.add_parser("start", help="start feature clarify interview")
    _add_opt_id(p_cl_s)
    _add_json(p_cl_s)
    p_cl_s.set_defaults(handler=_bind("clarify.start", _lazy_workflow("discovery", "clarify_start")))

    p_cl_sv = s_cl.add_parser("save", help="save clarify progress, settled Q&A, or open questions")
    _add_opt_id(p_cl_sv)
    p_cl_sv.add_argument("--title", help="refine short single-line task title (<= 100 chars)")
    p_cl_sv.add_argument("--result", help="summary of settled decisions")
    p_cl_sv.add_argument("--context", help="Markdown context or proposal shown to the human before the question")
    p_cl_sv.add_argument("--option", action="append", help="choice offered to the human (repeatable)")
    p_cl_sv.add_argument("--answer", help="answer recorded for `--question` or `--clear-questions`")
    qg = p_cl_sv.add_mutually_exclusive_group()
    qg.add_argument("--question", action="append", help="record an open human question, or settled Q&A when paired with `--answer` (repeatable)")
    qg.add_argument("--clear-questions", action="store_true", help="archive open questions as answered and clear them")
    _add_json(p_cl_sv)
    p_cl_sv.set_defaults(handler=_bind("clarify.save", _lazy_workflow("discovery", "clarify_save")))

    p_cl_d = s_cl.add_parser("done", help="complete clarify (refuses while open questions remain)")
    _add_opt_id(p_cl_d)
    p_cl_d.add_argument("--result", required=True, help="final shared understanding summary")
    p_cl_d.add_argument("--by", required=True, help="human confirming clarify completion")
    p_cl_d.add_argument("--words", required=True, help="human's exact words confirming clarify completion")
    _add_json(p_cl_d)
    p_cl_d.set_defaults(handler=_bind("clarify.done", _lazy_workflow("discovery", "clarify_done")))

    p_cl_gd = s_cl.add_parser("guide", help="print clarify guide")
    p_cl_gd.set_defaults(handler=_bind("clarify.guide", _lazy_workflow("discovery", "clarify_guide")))

    # Stage 1b: clarify bug {start|save|done|guide} (NO skip!)
    p_cb = s_cl.add_parser("bug", help="bug discussion & reproduction branch (no skip)")
    s_cb = p_cb.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_cb_s = s_cb.add_parser("start", help="start bug reproduction on base commit")
    _add_opt_id(p_cb_s)
    _add_json(p_cb_s)
    p_cb_s.set_defaults(handler=_bind("clarify.bug.start", _lazy_workflow("discovery", "clarify_bug_start")))

    p_cb_sv = s_cb.add_parser("save", help="save bug investigation notes, settled Q&A, or open questions")
    _add_opt_id(p_cb_sv)
    p_cb_sv.add_argument("--title", help="refine short single-line task title (<= 100 chars)")
    p_cb_sv.add_argument("--result", help="current hypothesis or findings")
    p_cb_sv.add_argument("--context", help="Markdown context or proposal shown to the human before the question")
    p_cb_sv.add_argument("--option", action="append", help="choice offered to the human (repeatable)")
    p_cb_sv.add_argument("--answer", help="answer recorded for `--question` or `--clear-questions`")
    bqg = p_cb_sv.add_mutually_exclusive_group()
    bqg.add_argument("--question", action="append", help="record an open question, or settled Q&A when paired with `--answer` (repeatable)")
    bqg.add_argument("--clear-questions", action="store_true", help="archive open questions as answered and clear them")
    _add_json(p_cb_sv)
    p_cb_sv.set_defaults(handler=_bind("clarify.bug.save", _lazy_workflow("discovery", "clarify_bug_save")))

    p_cb_d = s_cb.add_parser("done", help="confirm root cause, command, and red-test artifact")
    _add_opt_id(p_cb_d)
    p_cb_d.add_argument("--result", required=True, help="confirmed root cause")
    p_cb_d.add_argument("--command", required=True, help="command that reproduces the bug")
    p_cb_d.add_argument("--artifact", required=True, help="path to red-test patch/artifact file")
    p_cb_d.add_argument("--by", required=True, help="human confirming bug reproduction")
    p_cb_d.add_argument("--words", required=True, help="human's exact words confirming bug reproduction")
    _add_json(p_cb_d)
    p_cb_d.set_defaults(handler=_bind("clarify.bug.done", _lazy_workflow("discovery", "clarify_bug_done")))

    p_cb_gd = s_cb.add_parser("guide", help="print bug reproduction guide")
    p_cb_gd.set_defaults(handler=_bind("clarify.bug.guide", _lazy_workflow("discovery", "clarify_bug_guide")))

    # Stage 2: prototype {start|save|done|skip|guide}
    p_pr = top.add_parser("prototype", help="Stage 2: optional prototype before plan")
    s_pr = p_pr.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_pr_s = s_pr.add_parser("start", help="start prototyping")
    _add_opt_id(p_pr_s)
    _add_json(p_pr_s)
    p_pr_s.set_defaults(handler=_bind("prototype.start", _lazy_workflow("discovery", "prototype_start")))

    p_pr_sv = s_pr.add_parser("save", help="save prototype progress, artifact, settled Q&A, or open questions")
    _add_opt_id(p_pr_sv)
    p_pr_sv.add_argument("--title", help="refine short single-line task title (<= 100 chars)")
    p_pr_sv.add_argument("--result", help="notes on prototype variants")
    p_pr_sv.add_argument("--context", help="Markdown context or proposal shown to the human before the question")
    p_pr_sv.add_argument("--option", action="append", help="choice offered to the human (repeatable)")
    p_pr_sv.add_argument("--answer", help="answer recorded for `--question` or `--clear-questions`")
    p_pr_sv.add_argument("--artifact", help="path to prototype file")
    pqg = p_pr_sv.add_mutually_exclusive_group()
    pqg.add_argument("--question", action="append", help="record an open question, or settled Q&A when paired with `--answer` (repeatable)")
    pqg.add_argument("--clear-questions", action="store_true", help="archive open questions as answered and clear them")
    _add_json(p_pr_sv)
    p_pr_sv.set_defaults(handler=_bind("prototype.save", _lazy_workflow("discovery", "prototype_save")))

    p_pr_d = s_pr.add_parser("done", help="complete prototype (requires existing artifact)")
    _add_opt_id(p_pr_d)
    p_pr_d.add_argument("--result", required=True, help="chosen variant and rationale")
    p_pr_d.add_argument("--artifact", help="path to prototype file (required if not saved earlier)")
    p_pr_d.add_argument("--by", required=True, help="human confirming prototype choice")
    p_pr_d.add_argument("--words", required=True, help="human's exact words confirming prototype choice")
    _add_json(p_pr_d)
    p_pr_d.set_defaults(handler=_bind("prototype.done", _lazy_workflow("discovery", "prototype_done")))

    p_pr_sk = s_pr.add_parser("skip", help="skip prototype with explicit human confirmation")
    _add_opt_id(p_pr_sk)
    p_pr_sk.add_argument("--by", required=True, help="human confirming the skip")
    p_pr_sk.add_argument("--words", required=True, help="human's exact words confirming prototype skip")
    p_pr_sk.add_argument("--reason", default=None, help="optional reason summary (defaults to --words)")
    _add_json(p_pr_sk)
    p_pr_sk.set_defaults(handler=_bind("prototype.skip", _lazy_workflow("discovery", "prototype_skip")))

    p_pr_gd = s_pr.add_parser("guide", help="print prototype guide")
    p_pr_gd.set_defaults(handler=_bind("prototype.guide", _lazy_workflow("discovery", "prototype_guide")))

    # OpenSpec helpers: spec {list|show|start|check|apply|guide} (approved atomically at `plan approve`)
    p_sp = top.add_parser("spec", help="OpenSpec *what & why* helpers (`spec.md` -> `docs/spec/`, approved at `plan approve`)")
    s_sp = p_sp.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_sp_l = s_sp.add_parser("list", help="list all product rules in docs/spec/")
    _add_project_flags(p_sp_l)
    _add_json(p_sp_l)
    p_sp_l.set_defaults(handler=_bind("spec.list", _lazy_workflow("spec_plan", "spec_list")))

    p_sp_sh = s_sp.add_parser("show", help="show a single rule `area#rule` and its git history")
    p_sp_sh.add_argument("rule_id", metavar="AREA#RULE")
    _add_project_flags(p_sp_sh)
    _add_json(p_sp_sh)
    p_sp_sh.set_defaults(handler=_bind("spec.show", _lazy_workflow("spec_plan", "spec_show")))

    p_sp_st = s_sp.add_parser("start", help="create standalone `<task>/spec.md` draft")
    _add_opt_id(p_sp_st)
    _add_json(p_sp_st)
    p_sp_st.set_defaults(handler=_bind("spec.start", _lazy_workflow("spec_plan", "spec_start")))

    p_sp_ck = s_sp.add_parser("check", help="validate `<task>/spec.md` against `docs/spec/`")
    _add_opt_id(p_sp_ck)
    p_sp_ck.add_argument("--base", help="optional Git base commit override")
    _add_json(p_sp_ck)
    p_sp_ck.set_defaults(handler=_bind("spec.check", _lazy_workflow("spec_plan", "spec_check")))

    p_sp_ay = s_sp.add_parser("apply", help="apply approved spec to `docs/spec/` (review stage only)")
    _add_opt_id(p_sp_ay)
    _add_json(p_sp_ay)
    p_sp_ay.set_defaults(handler=_bind("spec.apply", _lazy_workflow("spec_plan", "spec_apply")))

    p_sp_gd = s_sp.add_parser("guide", help="print spec guide and format")
    p_sp_gd.set_defaults(handler=_bind("spec.guide", _lazy_workflow("spec_plan", "spec_guide")))

    # Stage 3: plan {start|compile|review|approve|base|guide} (Iron Gate #1 — NO plan skip!)
    p_pl = top.add_parser("plan", help="Stage 3: spec & implementation plan (Iron Gate #1; approval opens build)")
    s_pl = p_pl.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_pl_st = s_pl.add_parser("start", help="create `<task>/plan.md` draft")
    _add_opt_id(p_pl_st)
    _add_json(p_pl_st)
    p_pl_st.set_defaults(handler=_bind("plan.start", _lazy_workflow("spec_plan", "plan_start")))

    p_pl_im = s_pl.add_parser(
        "import",
        help="stage an external plan (and optional spec.md / summary.md) for Planner review, adaptation, and summarization",
    )
    _add_opt_id(p_pl_im)
    p_pl_im.add_argument("--plan", required=True, metavar="PATH", help="path to external plan.md file")
    p_pl_im.add_argument("--spec", default=None, metavar="PATH", help="optional path to external spec.md file")
    p_pl_im.add_argument("--summary", default=None, metavar="PATH", help="optional path to external summary.md file")
    _add_json(p_pl_im)
    p_pl_im.set_defaults(handler=_bind("plan.import", _lazy_workflow("spec_plan", "plan_import")))

    p_pl_cm = s_pl.add_parser("compile", help="validate and compile `plan.md` into task state")
    _add_opt_id(p_pl_cm)
    _add_json(p_pl_cm)
    p_pl_cm.set_defaults(handler=_bind("plan.compile", _lazy_workflow("spec_plan", "plan_compile")))

    p_pl_rv = s_pl.add_parser("review", help="validate `summary.md` and print revision hash for approval")
    _add_opt_id(p_pl_rv)
    _add_json(p_pl_rv)
    p_pl_rv.set_defaults(handler=_bind("plan.review", _lazy_workflow("spec_plan", "plan_review")))

    p_pl_ap = s_pl.add_parser("approve", help="record human plan approval and immediately open `build`")
    _add_opt_id(p_pl_ap)
    p_pl_ap.add_argument("--revision", required=True, help="revision hash from `runweld plan review`")
    p_pl_ap.add_argument("--by", required=True, help="approving human")
    p_pl_ap.add_argument("--words", required=True, help="human's approval words")
    p_pl_ap.add_argument("--acceptor", help="optional delegated acceptor for human-gate")
    p_pl_ap.add_argument("--authority", help="rationale for delegating acceptance")
    _add_json(p_pl_ap)
    p_pl_ap.set_defaults(handler=_bind("plan.approve", _lazy_workflow("spec_plan", "plan_approve")))

    p_pl_bs = s_pl.add_parser("base", help="update task base commit")
    p_pl_bs.add_argument("ref", metavar="REF", help="Git commit or branch")
    _add_opt_id(p_pl_bs)
    p_pl_bs.add_argument("--note", help="reason for updating base")
    _add_json(p_pl_bs)
    p_pl_bs.set_defaults(handler=_bind("plan.base", _lazy_workflow("spec_plan", "plan_base")))

    p_pl_bl = s_pl.add_parser("baseline", help="inspect, run, record, or accept baseline preflight on clean base")
    s_pl_bl = p_pl_bl.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_bl_st = s_pl_bl.add_parser("status", help="show baseline preflight status, environment versions, and step outcomes")
    _add_opt_id(p_bl_st)
    _add_json(p_bl_st)
    p_bl_st.set_defaults(handler=_bind("plan.baseline.status", _lazy_workflow("baseline", "baseline_status")))

    p_bl_rn = s_pl_bl.add_parser("run", help="run baseline preflight on the clean task base revision")
    _add_opt_id(p_bl_rn)
    p_bl_rn.add_argument("--detach", action="store_true", help="return after a confirmed start or immediate outcome (requires local hc)")
    p_bl_rn.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_bl_rn)
    p_bl_rn.set_defaults(handler=_bind("plan.baseline.run", _lazy_workflow("baseline", "baseline_run")))

    p_bl_rc = s_pl_bl.add_parser("record", help="record one baseline preflight step result bound to clean base")
    _add_opt_id(p_bl_rc)
    p_bl_rc.add_argument("--step", required=True, help="baseline step ID")
    p_bl_rc.add_argument("--status", required=True, choices=("passed", "failed", "not_applicable", "unavailable", "running"))
    p_bl_rc.add_argument("--base", help="base commit SHA tested (default: task base)")
    p_bl_rc.add_argument("--fault", choices=FAULT_CATEGORIES, help="failure category for failed/unavailable steps")
    p_bl_rc.add_argument("--exit-code", type=int, help="process exit code if applicable")
    p_bl_rc.add_argument("--detail", help="concise result detail or failure reason")
    p_bl_rc.add_argument("--log", help="path to existing baseline log under <task>/logs/")
    p_bl_rc.add_argument("--log-text", help="log output to redact and persist under <task>/logs/")
    p_bl_rc.add_argument("--env-json", help="optional JSON environment fingerprint override")
    p_bl_rc.add_argument("--repair-attempts", type=int, help="optional planner repair attempt count")
    p_bl_rc.add_argument("--keep-running", action="store_true", help="preserve aggregate running status while preflight continues")
    _add_json(p_bl_rc)
    p_bl_rc.set_defaults(handler=_bind("plan.baseline.record", _lazy_workflow("baseline", "baseline_record")))

    p_bl_ac = s_pl_bl.add_parser("accept", help="explicitly accept a failing baseline step as a known failure")
    _add_opt_id(p_bl_ac)
    p_bl_ac.add_argument("--step", required=True, help="failing baseline step ID to accept")
    p_bl_ac.add_argument("--reason", required=True, help="explanation for accepting this known baseline failure")
    p_bl_ac.add_argument("--by", required=True, help="operator accepting the known failure")
    p_bl_ac.add_argument("--words", required=True, help="operator's exact confirmation words")
    _add_json(p_bl_ac)
    p_bl_ac.set_defaults(handler=_bind("plan.baseline.accept", _lazy_workflow("baseline", "baseline_accept")))

    p_pl_gd = s_pl.add_parser("guide", help="print plan guide")
    p_pl_gd.set_defaults(handler=_bind("plan.guide", _lazy_workflow("spec_plan", "plan_guide")))

    # Stage 4: build {start|phase|owner|grant|decision|round|guide}
    p_bd = top.add_parser("build", help="Stage 4: phase execution, territories, decisions, and rounds")
    s_bd = p_bd.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_bd_st = s_bd.add_parser("start", help="initialize worktree setup and print ready phases")
    _add_opt_id(p_bd_st)
    _add_json(p_bd_st)
    p_bd_st.set_defaults(handler=_bind("build.start", _lazy_workflow("build", "build_start")))

    p_bd_ph = s_bd.add_parser("phase", help="manage individual build phases")
    s_bd_ph = p_bd_ph.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_ph_s = s_bd_ph.add_parser("start", help="start Phase N")
    p_ph_s.add_argument("n", type=int, metavar="N", help="phase number")
    _add_opt_id(p_ph_s)
    p_ph_s.add_argument("--note", help="optional note (required to reopen a done phase)")
    _add_json(p_ph_s)
    p_ph_s.set_defaults(handler=_bind("build.phase.start", _lazy_workflow("build", "build_phase_start")))

    p_ph_b = s_bd_ph.add_parser("brief", help="write implementer brief for Phase N")
    p_ph_b.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ph_b)
    p_ph_b.add_argument("--note", help="extra context for implementer")
    _add_json(p_ph_b)
    p_ph_b.set_defaults(handler=_bind("build.phase.brief", _lazy_workflow("build", "build_phase_brief")))

    p_ph_r = s_bd_ph.add_parser("report", help="record implementer report for Phase N")
    p_ph_r.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ph_r)
    p_ph_r.add_argument("--became", required=True, help="summary of what changed")
    p_ph_r.add_argument("--commit", action="append", required=True, help="commit SHA (repeatable)")
    p_ph_r.add_argument("--check", nargs=2, action="append", metavar=("CMD", "OUTCOME"), help="phase check outcome")
    p_ph_r.add_argument("--interfaces", default="none")
    _add_json(p_ph_r)
    p_ph_r.set_defaults(handler=_bind("build.phase.report", _lazy_workflow("build", "build_phase_report")))

    p_ph_d = s_bd_ph.add_parser("done", help="verify territory & commits and close Phase N")
    p_ph_d.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ph_d)
    _add_json(p_ph_d)
    p_ph_d.set_defaults(handler=_bind("build.phase.done", _lazy_workflow("build", "build_phase_done")))

    p_bd_ow = s_bd.add_parser("owner", help="check which phase owns PATH")
    p_bd_ow.add_argument("path", metavar="PATH")
    _add_opt_id(p_bd_ow)
    _add_json(p_bd_ow)
    p_bd_ow.set_defaults(handler=_bind("build.owner", _lazy_workflow("build", "build_owner")))

    p_bd_gr = s_bd.add_parser("grant", help="grant PATH to an active phase")
    p_bd_gr.add_argument("n", type=int, metavar="N")
    p_bd_gr.add_argument("path", metavar="PATH")
    _add_opt_id(p_bd_gr)
    _add_json(p_bd_gr)
    p_bd_gr.set_defaults(handler=_bind("build.grant", _lazy_workflow("build", "build_grant")))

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
    p_bd_dc.set_defaults(handler=_bind("build.decision", _lazy_workflow("build", "build_decision")))

    p_bd_rn = s_bd.add_parser("round", help="feedback / conflict rounds")
    s_bd_rn = p_bd_rn.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_rn_s = s_bd_rn.add_parser("start", help="open a new round from notes, judge verdict, or --conflict")
    _add_opt_id(p_rn_s)
    p_rn_s.add_argument("--conflict", help="merge conflict reason")
    p_rn_s.add_argument("--run", action="store_true", help="immediately drive the round through review, judge, and land")
    p_rn_s.add_argument("--detach", action="store_true", help="with --run, return after a confirmed start or immediate outcome (requires local hc)")
    p_rn_s.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_rn_s)
    p_rn_s.set_defaults(handler=_bind("build.round.start", _lazy_workflow("build", "build_round_start")))

    p_rn_b = s_bd_rn.add_parser("brief", help="write round brief")
    _add_opt_id(p_rn_b)
    _add_json(p_rn_b)
    p_rn_b.set_defaults(handler=_bind("build.round.brief", _lazy_workflow("build", "build_round_brief")))

    p_rn_r = s_bd_rn.add_parser("report", help="record round report")
    _add_opt_id(p_rn_r)
    p_rn_r.add_argument("--became", required=True)
    p_rn_r.add_argument("--commit", action="append", default=[])
    _add_json(p_rn_r)
    p_rn_r.set_defaults(handler=_bind("build.round.report", _lazy_workflow("build", "build_round_report")))

    p_rn_d = s_bd_rn.add_parser("done", help="close round and open verification cycle")
    _add_opt_id(p_rn_d)
    _add_json(p_rn_d)
    p_rn_d.set_defaults(handler=_bind("build.round.done", _lazy_workflow("build", "build_round_done")))

    p_bd_gd = s_bd.add_parser("guide", help="print build guide")
    p_bd_gd.set_defaults(handler=_bind("build.guide", _lazy_workflow("build", "build_guide")))

    # Stage 5: review {start|checks|brief|finding|complete|verify|fix|guide}
    p_rv = top.add_parser("review", help="Stage 5: parallel checks, code review, E2E verify, and fixes")
    s_rv = p_rv.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_rv_s = s_rv.add_parser("start", help="apply spec and open review cycle")
    _add_opt_id(p_rv_s)
    p_rv_s.add_argument("--note", help="optional review context after all phases are complete")
    _add_json(p_rv_s)
    p_rv_s.set_defaults(handler=_bind("review.start", _lazy_workflow("review", "review_start")))

    p_rv_ck = s_rv.add_parser("checks", help="record or reuse agent/engine check results")
    s_rv_ck = p_rv_ck.add_subparsers(dest="l3", metavar="ACTION", required=True)
    p_rv_ckr = s_rv_ck.add_parser("record", help="record check exit code bound to exact HEAD")
    _add_opt_id(p_rv_ckr)
    p_rv_ckr.add_argument("--cmd", required=True, help="check command string")
    p_rv_ckr.add_argument("--exit", dest="exit_code", type=int, required=True, help="process exit code")
    p_rv_ckr.add_argument("--head", help="commit SHA tested (default: current HEAD)")
    p_rv_ckr.add_argument("--log", help="optional path to saved check output log")
    p_rv_ckr.add_argument(
        "--classification",
        choices=CHECK_CLASSIFICATIONS,
        default=None,
        help="optional fault classification override for non-zero exit",
    )
    p_rv_ckr.add_argument("--reason", default=None, help="optional concise failure reason")
    p_rv_ckr.add_argument("--evidence", default=None, help="optional short redacted evidence excerpt")
    p_rv_ckr.add_argument("--baseline-match", dest="baseline_match", default=None, help="optional matched baseline step id")
    p_rv_ckr.add_argument("--uncertainty", default=None, help="optional explicit uncertainty note")
    p_rv_ckr.add_argument("--next-step", dest="next_step", default=None, help="optional recovery or next step")
    p_rv_ckr.add_argument("--retry-count", dest="retry_count", type=int, default=None, help="optional bounded retry count")
    p_rv_ckr.add_argument("--equivalence-key", dest="equivalence_key", default=None, help="optional precomputed equivalence fingerprint")
    p_rv_ckr.add_argument("--env-digest", dest="env_digest", default=None, help="optional precomputed runtime/env digest")
    clean_grp = p_rv_ckr.add_mutually_exclusive_group()
    clean_grp.add_argument("--clean", dest="clean_flag", action="store_true", default=None, help="mark check as executed on clean inputs")
    clean_grp.add_argument("--dirty", dest="clean_flag", action="store_false", help="mark check as executed on dirty inputs")
    p_rv_ckr.add_argument("--attempt-id", dest="attempt_id", type=int, default=None, help="optional attempt id for executed check")
    p_rv_ckr.add_argument("--role", default=None, help="role that executed the check (e.g. engine, verifier, judge, reviewer)")
    p_rv_ckr.add_argument("--params", default=None, help="optional check parameters identifier or JSON string")
    p_rv_ckr.add_argument("--fixture", default=None, help="optional fixture identifier")
    p_rv_ckr.add_argument("--force", action="store_true", help="mark this run as explicitly forced")
    p_rv_ckr.add_argument("--rerun-reason", dest="rerun_reason", default=None, help="optional explicit reason for forcing a fresh run")
    _add_json(p_rv_ckr)
    p_rv_ckr.set_defaults(handler=_bind("review.checks.record", _lazy_workflow("review", "review_checks_record")))

    p_rv_cku = s_rv_ck.add_parser("reuse", help="lookup and record reuse of a verified passing check receipt")
    _add_opt_id(p_rv_cku)
    p_rv_cku.add_argument("--cmd", required=True, help="check command string")
    p_rv_cku.add_argument("--role", default="agent", help="role requesting reuse (e.g. reviewer, verifier, judge)")
    p_rv_cku.add_argument("--head", help="commit SHA to match (default: current HEAD)")
    p_rv_cku.add_argument("--params", default=None, help="optional check parameters identifier or JSON string")
    p_rv_cku.add_argument("--fixture", default=None, help="optional fixture identifier")
    p_rv_cku.add_argument("--force", action="store_true", help="bypass reuse and require a fresh execution")
    p_rv_cku.add_argument("--reason", dest="rerun_reason", default=None, help="explicit rerun reason (bypasses reuse)")
    _add_json(p_rv_cku)
    p_rv_cku.set_defaults(handler=_bind("review.checks.reuse", _lazy_workflow("review", "review_checks_reuse")))

    p_rv_b = s_rv.add_parser("brief", help="write reviewer brief")
    _add_opt_id(p_rv_b)
    _add_json(p_rv_b)
    p_rv_b.set_defaults(handler=_bind("review.brief", _lazy_workflow("review", "review_brief")))

    p_rv_f = s_rv.add_parser("finding", help="record review finding (requires --assignment and --range)")
    _add_opt_id(p_rv_f)
    p_rv_f.add_argument("--assignment", required=True)
    p_rv_f.add_argument("--range", required=True)
    p_rv_f.add_argument("--kind", required=True, choices=FINDING_KINDS)
    p_rv_f.add_argument("--severity", choices=FINDING_SEVERITIES, default=None, help="finding severity tier (critical|major|minor|improvement)")
    p_rv_f.add_argument("--where", help="FILE:LINE (required for defects)")
    p_rv_f.add_argument("--source")
    p_rv_f.add_argument("--text", required=True)
    p_rv_f.add_argument("--again", help="prior defect ID if this finding survived a fix")
    _add_json(p_rv_f)
    p_rv_f.set_defaults(handler=_bind("review.finding", _lazy_workflow("review", "review_finding")))

    p_rv_c = s_rv.add_parser("complete", help="attest review completion for exact assignment and range")
    _add_opt_id(p_rv_c)
    p_rv_c.add_argument("--assignment", required=True)
    p_rv_c.add_argument("--range", required=True)
    p_rv_c.add_argument(
        "--coverage-json",
        default=None,
        help="optional JSON array of {req, status, evidence} requirement coverage entries",
    )
    _add_json(p_rv_c)
    p_rv_c.set_defaults(handler=_bind("review.complete", _lazy_workflow("review", "review_complete")))

    p_rv_v = s_rv.add_parser("verify", help="E2E verify briefs, results, and browser runner")
    s_rv_v = p_rv_v.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_vv_b = s_rv_v.add_parser("brief", help="write verify brief")
    _add_opt_id(p_vv_b)
    p_vv_b.add_argument("--cases", default="", help="comma-separated Done case numbers")
    p_vv_b.add_argument("--note", help="optional extra context or incremental verification note")
    _add_json(p_vv_b)
    p_vv_b.set_defaults(handler=_bind("review.verify.brief", _lazy_workflow("review", "review_verify_brief")))

    p_vv_r = s_rv_v.add_parser("result", help="record ordered step evidence for a Done case at the current cycle and HEAD")
    _add_opt_id(p_vv_r)
    p_vv_r.add_argument("--cycle", type=int, required=True)
    p_vv_r.add_argument("--head", required=True)
    p_vv_r.add_argument("--case", type=int, required=True)
    p_vv_r.add_argument("--steps-json", required=True, help="ordered JSON list of approved step outcomes and capture paths")
    p_vv_r.add_argument("--outcome", choices=VERIFY_OUTCOMES, help="optional assertion of the derived case outcome")
    p_vv_r.add_argument("--width", type=int)
    _add_json(p_vv_r)
    p_vv_r.set_defaults(handler=_bind("review.verify.result", _lazy_workflow("review", "review_verify_result")))

    p_vv_br = s_rv_v.add_parser("browser", help="invoke tab.mjs browser automation helper")
    p_vv_br.add_argument("browser_args", nargs=argparse.REMAINDER)
    p_vv_br.set_defaults(handler=_bind("review.verify.browser", _lazy_workflow("review", "review_verify_browser")))

    p_rv_fx = s_rv.add_parser("fix", help="bounded fix loop inside verification cycle")
    s_rv_fx = p_rv_fx.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_fx_s = s_rv_fx.add_parser("start", help="open a fix for open defects/failures")
    _add_opt_id(p_fx_s)
    _add_json(p_fx_s)
    p_fx_s.set_defaults(handler=_bind("review.fix.start", _lazy_workflow("review", "review_fix_start")))

    p_fx_b = s_rv_fx.add_parser("brief", help="write fix brief")
    _add_opt_id(p_fx_b)
    _add_json(p_fx_b)
    p_fx_b.set_defaults(handler=_bind("review.fix.brief", _lazy_workflow("review", "review_fix_brief")))

    p_fx_r = s_rv_fx.add_parser("report", help="record fix report")
    _add_opt_id(p_fx_r)
    p_fx_r.add_argument("--became", required=True)
    p_fx_r.add_argument("--commit", action="append", default=[])
    _add_json(p_fx_r)
    p_fx_r.set_defaults(handler=_bind("review.fix.report", _lazy_workflow("review", "review_fix_report")))

    p_fx_d = s_rv_fx.add_parser("done", help="close fix")
    _add_opt_id(p_fx_d)
    _add_json(p_fx_d)
    p_fx_d.set_defaults(handler=_bind("review.fix.done", _lazy_workflow("review", "review_fix_done")))

    p_rv_dv = s_rv.add_parser("deviation", help="inspect or approve task-scoped check/baseline deviations")
    s_rv_dv = p_rv_dv.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_dv_ls = s_rv_dv.add_parser("list", help="list unplanned check/baseline findings and approved deviations for HEAD")
    _add_opt_id(p_dv_ls)
    _add_json(p_dv_ls)
    p_dv_ls.set_defaults(handler=_bind("review.deviation.list", _lazy_workflow("review", "review_deviation_list")))

    p_dv_ap = s_rv_dv.add_parser("approve", help="approve a specific check/baseline deviation scoped to this task and HEAD")
    _add_opt_id(p_dv_ap)
    p_dv_ap.add_argument("--item", required=True, metavar="ITEM_ID", help="blocking finding ID from `runweld review deviation list`")
    p_dv_ap.add_argument("--by", required=True, help="owner approving the deviation")
    p_dv_ap.add_argument("--reason", required=True, help="why this check/baseline deviation is justified for this task")
    _add_json(p_dv_ap)
    p_dv_ap.set_defaults(handler=_bind("review.deviation.approve", _lazy_workflow("review", "review_deviation_approve")))

    p_rv_gd = s_rv.add_parser("guide", help="print review & gate guide")
    p_rv_gd.set_defaults(handler=_bind("review.guide", _lazy_workflow("review", "review_guide")))

    # Stage 6: judge {brief|answer|verdict|land|guide}
    p_jd = top.add_parser("judge", help="Stage 6: fresh judge verdicts and hybrid land")
    s_jd = p_jd.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_jd_b = s_jd.add_parser("brief", help="write read-only judge brief")
    _add_opt_id(p_jd_b)
    p_jd_b.add_argument("--note", help="optional E2E exception note")
    _add_json(p_jd_b)
    p_jd_b.set_defaults(handler=_bind("judge.brief", _lazy_workflow("judge", "judge_brief")))

    p_jd_a = s_jd.add_parser("answer", help="explicitly record human answer to a pending judge question")
    _add_opt_id(p_jd_a)
    p_jd_a.add_argument("--text", required=True, help="human's answer")
    p_jd_a.add_argument("--run", action="store_true", help="immediately resume autonomous execution after recording the answer")
    p_jd_a.add_argument("--detach", action="store_true", help="with --run, return after a confirmed start or immediate outcome (requires local hc)")
    p_jd_a.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_jd_a)
    p_jd_a.set_defaults(handler=_bind("judge.answer", _lazy_workflow("judge", "judge_answer")))

    p_jd_v = s_jd.add_parser("verdict", help="record judge verdict")
    s_jd_v = p_jd_v.add_subparsers(dest="l3", metavar="KIND", required=True)

    def _add_common_verdict_flags(vp: argparse.ArgumentParser) -> None:
        _add_opt_id(vp)
        vp.add_argument("--report", required=True, help="judge assessment")
        vp.add_argument("--predicted", choices=("pass", "round"), help="required on first substantive verdict")
        vp.add_argument("--engine", help="judge model/engine name (required on first substantive verdict)")
        vp.add_argument("--retro", choices=("yes", "no"), help="whether post-finish retro is recommended (required on pass)")
        vp.add_argument("--retro-reason", dest="retro_reason", default=None, help="concise 1-line reason when --retro yes")
        vp.add_argument("--decide", nargs=3, action="append", metavar=("ID", "ACTION", "REASON"))
        vp.add_argument("--changes-json", help="JSON array of observable behavior changes mapped to plan/spec references")
        vp.add_argument("--evidence-note", help="explain incomplete E2E evidence for a round or question")
        _add_json(vp)

    p_vp = s_jd_v.add_parser("pass", help="pass verification and open land")
    _add_common_verdict_flags(p_vp)
    p_vp.set_defaults(handler=_bind("judge.verdict.pass", _lazy_workflow("judge", "judge_verdict", kind="pass")))

    p_vr = s_jd_v.add_parser("round", help="request a feedback round (optionally also asking a human --question)")
    _add_common_verdict_flags(p_vr)
    p_vr.add_argument("--note", nargs=2, action="append", required=True, metavar=("TEXT", "CAUSE"))
    p_vr.add_argument("--question", help="optional product question preserved independently across the round")
    p_vr.set_defaults(handler=_bind("judge.verdict.round", _lazy_workflow("judge", "judge_verdict", kind="round")))

    p_vq = s_jd_v.add_parser("question", help="ask the human a product question")
    _add_common_verdict_flags(p_vq)
    p_vq.add_argument("--question", required=True, help="question for the human")
    p_vq.set_defaults(handler=_bind("judge.verdict.question", _lazy_workflow("judge", "judge_verdict", kind="question")))

    p_ve = s_jd_v.add_parser("evidence-owed", help="request missing reviewer or verify evidence")
    _add_opt_id(p_ve)
    p_ve.add_argument("--owed", required=True, choices=("reviewer", "verify"))
    p_ve.add_argument(
        "--reviewer-scope",
        dest="reviewer_scope",
        choices=REVIEWER_SCOPES,
        default=None,
        help="optional reviewer scope when --owed reviewer (use 'full' to force Full review from task base)",
    )
    p_ve.add_argument("--case", type=int, action="append", default=[])
    p_ve.add_argument("--decide", nargs=3, action="append", metavar=("ID", "ACTION", "REASON"))
    p_ve.add_argument("--report", required=True)
    _add_json(p_ve)
    p_ve.set_defaults(handler=_bind("judge.verdict.evidence-owed", _lazy_workflow("judge", "judge_verdict", kind="evidence-owed")))

    p_jd_l = s_jd.add_parser("land", help="back up the judged commit, prepare and record history, then verify the tree")
    s_jd_l = p_jd_l.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_lb = s_jd_l.add_parser("backup", help="create backup/<branch>-N and record checked tree_id")
    _add_opt_id(p_lb)
    _add_json(p_lb)
    p_lb.set_defaults(handler=_bind("judge.land.backup", _lazy_workflow("judge", "judge_land_backup")))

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
    p_lrec.set_defaults(handler=_bind("judge.land.record", _lazy_workflow("judge", "judge_land_record")))

    p_lv = s_jd_l.add_parser("verify", help="verify the recorded HEAD tree against the backup and open human-gate")
    _add_opt_id(p_lv)
    _add_json(p_lv)
    p_lv.set_defaults(handler=_bind("judge.land.verify", _lazy_workflow("judge", "judge_land_verify")))

    p_la = s_jd_l.add_parser("accept-diff", help="accept a recorded landing's tree difference with a reason for Human Gate")
    _add_opt_id(p_la)
    p_la.add_argument("--note", required=True, help="why the tree diff is acceptable")
    _add_json(p_la)
    p_la.set_defaults(handler=_bind("judge.land.accept-diff", _lazy_workflow("judge", "judge_land_accept_diff")))

    p_lr = s_jd_l.add_parser("revert", help="reset branch to backup/<branch>-N (only in judge/human-gate)")
    _add_opt_id(p_lr)
    p_lr.add_argument("--force", action="store_true", help="discard uncommitted worktree changes before resetting")
    _add_json(p_lr)
    p_lr.set_defaults(handler=_bind("judge.land.revert", _lazy_workflow("judge", "judge_land_revert")))

    p_jd_gd = s_jd.add_parser("guide", help="print judge & land guide")
    p_jd_gd.set_defaults(handler=_bind("judge.guide", _lazy_workflow("judge", "judge_guide")))

    # Stage 7: human-gate {page|note|accept|guide}
    p_hg = top.add_parser("human-gate", help="Stage 7: human review page, feedback notes, and acceptance")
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
    p_pw.set_defaults(handler=_bind("human-gate.page.write", _lazy_workflow("human_gate", "human_gate_page_write")))

    p_ps = s_hg_p.add_parser("show", help="display the published human-gate review guide")
    _add_opt_id(p_ps)
    _add_json(p_ps)
    p_ps.set_defaults(handler=_bind("human-gate.page.show", _lazy_workflow("human_gate", "human_gate_page_show")))

    p_hg_n = s_hg.add_parser("note", help="manage human feedback notes")
    s_hg_n = p_hg_n.add_subparsers(dest="l3", metavar="ACTION", required=True)

    p_na = s_hg_n.add_parser("add", help="add a feedback note")
    _add_opt_id(p_na)
    p_na.add_argument("--text", required=True)
    p_na.add_argument("--cause", required=True, choices=NOTE_CAUSES)
    _add_json(p_na)
    p_na.set_defaults(handler=_bind("human-gate.note.add", _lazy_workflow("human_gate", "human_gate_note_add")))

    p_ne = s_hg_n.add_parser("edit", help="edit an open note or tag its --source")
    p_ne.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_ne)
    p_ne.add_argument("--text")
    p_ne.add_argument("--cause", choices=NOTE_CAUSES)
    p_ne.add_argument("--source", help="root-cause phase tag (e.g. P1 or missed)")
    _add_json(p_ne)
    p_ne.set_defaults(handler=_bind("human-gate.note.edit", _lazy_workflow("human_gate", "human_gate_note_edit")))

    p_nd = s_hg_n.add_parser("drop", help="drop an open human note")
    p_nd.add_argument("n", type=int, metavar="N")
    _add_opt_id(p_nd)
    _add_json(p_nd)
    p_nd.set_defaults(handler=_bind("human-gate.note.drop", _lazy_workflow("human_gate", "human_gate_note_drop")))

    p_hg_ac = s_hg.add_parser("accept", help="record explicit human acceptance and open Stage 8 (`finish`)")
    _add_opt_id(p_hg_ac)
    p_hg_ac.add_argument("--by", required=True)
    p_hg_ac.add_argument("--words", required=True)
    p_hg_ac.add_argument("--page-revision", help="reviewed revision from `runweld human-gate page show [TASK_ID] --json` (refuses on mismatch)")
    _add_json(p_hg_ac)
    p_hg_ac.set_defaults(handler=_bind("human-gate.accept", _lazy_workflow("human_gate", "human_gate_accept")))

    p_hg_gd = s_hg.add_parser("guide", help="print human-gate & rounds guide")
    p_hg_gd.set_defaults(handler=_bind("human-gate.guide", _lazy_workflow("human_gate", "human_gate_guide")))

    # Stage 8: finish {apply|link|confirm|cleanup|guide}
    p_fn = top.add_parser("finish", help="Stage 8: merge / PR integration and worktree cleanup")
    s_fn = p_fn.add_subparsers(dest="l2", metavar="ACTION", required=True)

    p_fn_a = s_fn.add_parser("apply", help="perform local merge (ff-only/no-ff) or show PR instructions")
    _add_opt_id(p_fn_a)
    _add_json(p_fn_a)
    p_fn_a.set_defaults(handler=_bind("finish.apply", _lazy_workflow("finish", "finish_apply")))

    p_fn_l = s_fn.add_parser("link", help="record the opened PR/MR URL")
    p_fn_l.add_argument("url", metavar="URL")
    _add_opt_id(p_fn_l)
    _add_json(p_fn_l)
    p_fn_l.set_defaults(handler=_bind("finish.link", _lazy_workflow("finish", "finish_link")))

    p_fn_c = s_fn.add_parser("confirm", help="confirm external PR/MR merged and clean up worktree")
    _add_opt_id(p_fn_c)
    _add_json(p_fn_c)
    p_fn_c.set_defaults(handler=_bind("finish.confirm", _lazy_workflow("finish", "finish_confirm")))

    p_fn_cl = s_fn.add_parser("cleanup", help="retry worktree cleanup after removing unknown ignored files")
    _add_opt_id(p_fn_cl)
    _add_json(p_fn_cl)
    p_fn_cl.set_defaults(handler=_bind("finish.cleanup", _lazy_workflow("finish", "finish_cleanup")))

    p_fn_rp = s_fn.add_parser("report", help="inspect schema, validate, or generate a portable final report")
    p_fn_rp.add_argument("action_or_id", nargs="?", metavar="ACTION|TASK_ID", help="`schema`, `check`, or an integrated task ID")
    p_fn_rp.add_argument("target_id", nargs="?", metavar="TASK_ID", help="task ID for `check`")
    p_fn_rp.add_argument("-f", "--factory", default=None, help="factory name")
    p_fn_rp.add_argument("-p", "--project", default=None, help="project slug or factory/slug")
    p_fn_rp.add_argument("--stdin", action="store_true", help="read candidate final report JSON from stdin for `check`")
    p_fn_rp.add_argument("--runner-bin", action="append", metavar="NAME=PATH", help="override CLI binary path for a runner")
    _add_json(p_fn_rp)
    p_fn_rp.set_defaults(handler=_bind("finish.report", _lazy_workflow("finish", "finish_report")))

    p_fn_rt = s_fn.add_parser("retro", help="preview or explicitly apply candidate lessons from a finished task")
    _add_opt_id(p_fn_rt)
    p_fn_rt.add_argument(
        "--apply",
        default=None,
        metavar="IDS",
        help="explicitly approve and append selected lessons (`all` or comma-separated indices/IDs like `1,2` or `L1`)",
    )
    _add_json(p_fn_rt)
    p_fn_rt.set_defaults(handler=_bind("finish.retro", _lazy_workflow("retro", "finish_retro")))

    p_fn_gd = s_fn.add_parser("guide", help="print finish guide")
    p_fn_gd.set_defaults(handler=_bind("finish.guide", _lazy_workflow("finish", "finish_guide")))


def build_stage_parser() -> argparse.ArgumentParser:
    """Build a standalone parser containing the eight workflow stages (plus spec helpers) for in-process dispatch."""
    root = argparse.ArgumentParser(prog="runweld")
    top = root.add_subparsers(dest="l1", metavar="COMMAND", required=True)
    register_stage_subparsers(top)
    return root


def run_workflow_commands(task_ref: TaskRef, commands: list[list[str]]) -> None:
    """Parse and execute workflow stage commands in-process without CLI formatting."""
    if not commands:
        return
    from runweld.workflow.common import WorkflowResult

    parser = build_stage_parser()
    for command in commands:
        errors = StringIO()
        with redirect_stderr(errors):
            try:
                args = parser.parse_args(command)
            except SystemExit as exc:
                raise RunweldError("orchestrator-cli-failed", errors.getvalue().strip()) from exc
        args.project = task_ref.project.key
        args.json = getattr(args, "json", False)
        res = args.handler(args)
        rc = res.exit_code if isinstance(res, WorkflowResult) else (res if isinstance(res, int) else 0)
        if rc:
            raise RunweldError("orchestrator-cli-failed", f"runweld {' '.join(command[:3])} failed")
