# SPDX-License-Identifier: MIT
"""``place_board``: S0 contract -> S1 fixed -> S2b sides -> S3 global -> S4 legalize -> S5 anneal -> write.

S6a and S2 macros arrive in F3; this pipeline routes everything with S6c
(Freerouting) through the strict route check, then evaluates (S7).  The input
file is only read; the result is a new board plus ``run_report.json``.

``mode`` selects the global stage (DG-F1): ``analytical`` (S3) or ``sa_only``
(a deterministic greedy start, then the same S4 and S5).
"""

from __future__ import annotations

import copy
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from shapely.geometry import Polygon

from .. import quality
from .. import report as run_report
from ..eval import congestion, legality
from ..eval.metrics import critical_loops_intent, crossings, hpwl, regularity, rudy
from ..eval.score import DECAP_BAD_MM, DECAP_GOOD_MM, evaluate
from ..intent import model
from ..io.kicad import read_board
from ..render import Panel, gallery
from ..toolchain import RUNTIME_DIR
from . import (
    analytical,
    blocks,
    decap,
    domains,
    escape,
    mechanical,
    problem,
    review,
    rigid,
    rooms,
)
from . import route_chain as route_chain_mod
from . import sizing as sizing_mod

SA_MOVES_PER_PART = 2500  # declared: adaptive annealing budget scales cleanly across small and >=300-part boards
SA_MIN_MOVES = 200_000
SA_MAX_MOVES = 1_200_000  # raised from 300k in Phase 1A to prevent SA starvation on >=175-part boards
MODES = ("analytical", "sa_only")
W_CROSS = 2.0  # declared: cost of one pin-pair crossing in mm of wirelength
LEGALIZE_STEP_MM = 0.2
LEGALIZE_RETRIES = 2
LARGE_LEGALIZE_MOVABLE = 300
LARGE_LEGALIZE_RINGS = 80
MAX_CORRIDOR_TRIALS = 24
MAX_INFLATION_ROUNDS = 3
INFLATION_TIME_GUARD_S = 180.0  # reserve headroom for passive alignment within the 300s S0-S5 gate
NEAR_SATURATION_UTIL = 0.85  # trigger mild cell inflation on hotspots >= 85% utilization even when overflow == 0
PARALLEL_MIN_MOVABLE = 15  # skip Windows process-spawn overhead on tiny boards
PARALLEL_MAX_WORKERS = 5  # run up to 5 floorplan variants in 1 parallel wave on multi-core CPUs

DEFAULT_STRATEGY: dict = {
    "placement_mode": "best",
    "regularity_weight": None,
    "crossing_weight": None,
    "restarts": None,
    "soft_overlap_phase": True,
    "s6a_mains_highways": True,
    "s6a_power_first": False,
    "s6a_escape_signals": False,
    "s6a_microvia": "auto",
    "hv_outer_only": "auto",
    "fast_net_layer_lock": "auto",
    "closed_loop_repair": "auto",
    "stackup_policy": "locked",
    "compact_outline": False,
    "auto_size_outline": False,
    "center_on_sheet": False,
    "floorplan_rooms": "auto",
    # PR 2: move one end of a differential pair that cannot route and keep the move only if a real
    # trial route closes the pair without collateral damage (place/interface_fit.py)
    "interface_fit": "off",
    # PR 5: answer route failures (open pair, supply pads cut off) with local placement changes that a
    # real trial route must confirm (place/route_repair.py)
    "route_repair": "off",
    # PR 2A: select the winning floorplan variant by running a fast deterministic 2-pass trial route
    # on a diverse Top-K pool (K determined from Board IR, P7) instead of pre-route pro_score alone.
    "trial_route_select": "off",
}


def normalize_strategy(strategy: dict | None) -> dict:
    """Validate and normalize a Bounded Freedom strategy dictionary."""
    out = dict(DEFAULT_STRATEGY)
    if not strategy:
        return out
    if not isinstance(strategy, dict):
        raise ValueError("strategy must be a dictionary")
    unknown = sorted(set(strategy) - set(DEFAULT_STRATEGY))
    if unknown:
        raise ValueError(f"unsupported strategy key(s): {unknown}")
    out.update(strategy)
    if out["placement_mode"] == "sa":
        out["placement_mode"] = "sa_only"
    if out["placement_mode"] not in ("best", "analytical", "sa_only"):
        raise ValueError(f"unsupported strategy.placement_mode: {out['placement_mode']!r}")
    if out["regularity_weight"] is not None:
        rw = float(out["regularity_weight"])
        if not (0.0 <= rw <= 20.0):
            raise ValueError("strategy.regularity_weight must be between 0.0 and 20.0")
        out["regularity_weight"] = rw
    if out["crossing_weight"] is not None:
        cw = float(out["crossing_weight"])
        if not (0.0 <= cw <= 25.0):
            raise ValueError("strategy.crossing_weight must be between 0.0 and 25.0")
        out["crossing_weight"] = cw
    if out["restarts"] is not None:
        rs = int(out["restarts"])
        if not (1 <= rs <= 8):
            raise ValueError("strategy.restarts must be between 1 and 8")
        out["restarts"] = rs
    if out["s6a_microvia"] not in ("auto", "on", "off"):
        raise ValueError(f"unsupported strategy.s6a_microvia: {out['s6a_microvia']!r}")
    if out["hv_outer_only"] not in ("auto", "on", "off"):
        raise ValueError(f"unsupported strategy.hv_outer_only: {out['hv_outer_only']!r}")
    if out["fast_net_layer_lock"] not in ("auto", "strict", "off"):
        raise ValueError(f"unsupported strategy.fast_net_layer_lock: {out['fast_net_layer_lock']!r}")
    if out["closed_loop_repair"] not in ("auto", "off"):
        raise ValueError(f"unsupported strategy.closed_loop_repair: {out['closed_loop_repair']!r}")
    if out["stackup_policy"] not in ("locked", "propose"):
        raise ValueError(f"unsupported strategy.stackup_policy: {out['stackup_policy']!r}")
    if out["route_repair"] not in ("auto", "off"):
        raise ValueError(f"unsupported strategy.route_repair: {out['route_repair']!r}")
    if out["trial_route_select"] not in ("auto", "off"):
        raise ValueError(f"unsupported strategy.trial_route_select: {out['trial_route_select']!r}")
    if out["interface_fit"] not in ("auto", "off"):
        raise ValueError(f"unsupported strategy.interface_fit: {out['interface_fit']!r}")
    if out["floorplan_rooms"] not in ("auto", "on", "off"):
        raise ValueError(f"unsupported strategy.floorplan_rooms: {out['floorplan_rooms']!r}")
    for bkey in ("soft_overlap_phase", "s6a_mains_highways", "s6a_power_first",
                 "s6a_escape_signals", "compact_outline", "auto_size_outline", "center_on_sheet"):
        out[bkey] = bool(out[bkey])
    if out["compact_outline"]:
        # mechanical.compact_outline only edits the in-memory outline; nothing writes Edge.Cuts back,
        # so accepting the flag would record a strategy the delivered board does not have.
        raise ValueError("strategy.compact_outline is not supported by place_board (the outline is never "
                         "written back); use strategy.auto_size_outline, or resize Edge.Cuts in KiCad and re-run")
    return out


def _solve_one(board, *, side_policy: str, mode: str, seed: int, intent: dict | None = None,
               floorplan: bool = False, reserve: bool = False, rigid_blocks: bool = False,
               budget_divisor: int = 1, w_reg: float | None = None, w_cross_override: float | None = None,
               soft_overlap_phase: bool = True, precision_terms: bool = True,
               sa_flags: dict | None = None, room_plan=None,
               _allow_domain_split: bool = True) -> tuple:
    """S1 to S5 on the IR with one global stage; returns (placed board, stage report)."""
    t0 = time.monotonic()
    timings: dict[str, float] = {}
    pb = problem.build(
        board, side_policy=side_policy, intent=intent, floorplan=floorplan,
        reserve=reserve, precision_terms=precision_terms, sa_flags=sa_flags,
        room_plan=room_plan,
    )
    if _allow_domain_split:
        doms = domains.decompose_isolated_domains(board, set(pb.fixed))
        if doms:
            merged = board.copy()
            dom_reports = []
            sum_total = 0.0
            sum_hpwl = 0.0
            sum_cross = 0.0
            for dom_idx, (reg_poly, dom_movable) in enumerate(doms):
                sub_board, sub_intent = domains.make_domain_subboard(
                    board, reg_poly, set(pb.fixed), dom_movable, intent=intent,
                )
                sub_placed, sub_info = _solve_one(
                    sub_board, side_policy=side_policy, mode=mode, seed=seed + dom_idx,
                    intent=sub_intent, floorplan=floorplan, reserve=reserve,
                    rigid_blocks=rigid_blocks, budget_divisor=max(1, budget_divisor),
                    w_reg=w_reg, w_cross_override=w_cross_override, soft_overlap_phase=soft_overlap_phase,
                    precision_terms=precision_terms, sa_flags=sa_flags,
                    _allow_domain_split=False,
                )
                for ref in dom_movable:
                    sp = sub_placed.fp(ref)
                    mp = merged.fp(ref)
                    mp.x, mp.y, mp.rotation, mp.side = sp.x, sp.y, sp.rotation, sp.side
                cf = sub_info.get("cost_final") or {}
                sum_total += float(cf.get("total", 0.0))
                sum_hpwl += float(cf.get("hpwl", 0.0))
                sum_cross += float(cf.get("crossings", 0.0))
                dom_reports.append({
                    "domain": dom_idx,
                    "area_mm2": round(float(reg_poly.area), 1),
                    "movable": len(dom_movable),
                    "s4_failed": sub_info.get("s4_failed", []),
                    "illegal_after_s5": sub_info.get("illegal_after_s5", []),
                    "strict_violations": sub_info.get("strict_violations", 0),
                    "cost_total": round(float(cf.get("total", 0.0)), 2),
                })
            findings = legality.check(merged, fixed=set(pb.fixed))
            violations = sum(not f.fixed for f in findings)
            cost_summary = {"total": round(sum_total, 4), "hpwl": round(sum_hpwl, 4), "crossings": round(sum_cross, 4)}
            info = {
                "mode": mode, "side_policy": side_policy, "seed": seed,
                "movable": sum(1 for p in pb.parts if not p[5]),
                "fixed": pb.fixed,
                "isolated_domains": dom_reports,
                "s4_failed": [r for dr in dom_reports for r in dr["s4_failed"]],
                "illegal_after_s5": [r for dr in dom_reports for r in dr["illegal_after_s5"]],
                "strict_violations": violations,
                "cost_after_s4": cost_summary,
                "cost_final": cost_summary,
                "timings": {"total_domains": round(time.monotonic() - t0, 2)},
                "seconds_s0_s5": round(time.monotonic() - t0, 2),
            }
            return merged, info
    timings["s0_s2b"] = round(time.monotonic() - t0, 2)
    movable = sum(1 for p in pb.parts if not p[5])
    t = time.monotonic()
    solver_pb, retained, macros = pb, list(range(len(pb.parts))), {}
    if intent and intent.get("arrays"):
        macros.update(rigid.compile_array_macros(pb, intent))
    if rigid_blocks and intent:
        groups = {}
        seeded_poses, _, _ = blocks.seed(
            pb, intent, _greedy_start(pb), groups=groups,
            allowed_kinds=blocks.RIGID_MACRO_KINDS, density_adaptive_gap=True,
        )
        block_macros = rigid.compile_macros(pb, seeded_poses, groups)
        used_by_arrays = {p.ref for m in macros.values() for p in m.parts}
        for root, bm in block_macros.items():
            if not any(p.ref in used_by_arrays for p in bm.parts):
                macros[root] = bm
    if macros:
        solver_pb, retained = rigid.collapse(pb, macros)
    if mode == "analytical":
        s3 = analytical.global_place(solver_pb, max_iters=analytical.MAX_ITERS // budget_divisor)
        start = s3.poses
        s3_info = {"iterations": s3.iterations, "overflow": s3.overflow, "wa_wirelength": s3.wirelength}
    elif mode == "sa_only":
        start = _greedy_start(solver_pb)
        s3_info = {"start": "greedy spiral at the board centre"}
    else:
        raise ValueError(f"unknown mode {mode!r}")
    priority, seeded = [], 0
    if floorplan and intent and not macros:
        start, priority, seeded = blocks.seed(pb, intent, start)
        s3_info["block_seeded_parts"] = seeded
    if mode == "sa_only" and room_plan is not None and getattr(room_plan, "rooms", None) and not macros:
        start = rooms.seed_poses_in_rooms(solver_pb, room_plan, start)
        s3_info["room_seeded_parts"] = len(room_plan.member_to_room)
    timings["s3"] = round(time.monotonic() - t, 2)
    diag = problem.board_diag(pb)
    w_cross = (
        float(w_cross_override)
        if w_cross_override is not None
        else W_CROSS * max(1.0, min(2.5, diag / 90.0))
    )
    core = problem.rust_problem(solver_pb, w_cross=w_cross, w_reg=w_reg)
    core.set_positions([pose if not part[5] else (part[7], part[8], part[9]) for pose, part in zip(start, solver_pb.parts,
                                                                                                strict=True)])
    # Phase-1 Soft-Overlap Tunneling SA: untangles dense starts BEFORE strict legalization, with a
    # strict pre-tunnel fallback so legalization can never regress on ultra-dense boards.
    pre_tunnel_poses = core.positions()
    soft_tunnel_stats = None
    if soft_overlap_phase and movable >= 8 and hasattr(core, "anneal_soft_tunnel"):
        tunnel_iters = min(60_000, max(12_000, 600 * movable)) // budget_divisor
        soft_tunnel_stats = core.anneal_soft_tunnel(tunnel_iters, seed, max(diag * 0.25, 2.0), 0.5)
    t = time.monotonic()
    start_poses = core.positions()
    large = movable >= LARGE_LEGALIZE_MOVABLE
    legalize_step = max(LEGALIZE_STEP_MM, diag / LARGE_LEGALIZE_RINGS) if large else LEGALIZE_STEP_MM
    retry_step = max(LEGALIZE_STEP_MM, legalize_step * 0.75) if large else LEGALIZE_STEP_MM / 2
    # Place large ICs/packages (>= 12 mm^2) ahead of small block passives so tiny decaps cannot crowd out ICs.
    def _large_ic_first(prio_list: list[int]) -> list[int]:
        big_ics = [
            idx for idx, p in enumerate(solver_pb.parts)
            if not p[5] and (p[2] - p[0]) * (p[3] - p[1]) >= 12.0
        ]
        seen_p: set[int] = set()
        merged_p: list[int] = []
        for idx in big_ics + list(prio_list):
            if idx not in seen_p:
                seen_p.add(idx)
                merged_p.append(idx)
        return merged_p

    eff_priority = _large_ic_first(priority)
    failed = core.legalize(legalize_step, diag, eff_priority)
    retries = 0
    while failed and retries < LEGALIZE_RETRIES:  # deterministic retry: the parts left over go first
        retries += 1
        if not large:
            core.set_positions(start_poses)
            step = retry_step
        else:
            # On large boards, keep successful coarse poses and use a finer step when only a few parts remain.
            step = max(LEGALIZE_STEP_MM, 0.4) if len(failed) <= 8 else retry_step
        failed = core.legalize(step, diag, sorted(set(failed)))
    if failed and soft_tunnel_stats is not None:
        # Strict zero-regression fallback: if soft tunneling could not fully legalize, try pre-tunnel start.
        tunnel_poses = core.positions()
        tunnel_failed = list(failed)
        core.set_positions(pre_tunnel_poses)
        fb_failed = core.legalize(legalize_step, diag, eff_priority)
        if fb_failed:
            core.set_positions(pre_tunnel_poses)
            fb_failed = core.legalize(retry_step, diag, sorted(set(fb_failed)))
        if len(fb_failed) < len(tunnel_failed):
            failed = fb_failed
            soft_tunnel_stats["fallback_used"] = 1.0
        else:
            core.set_positions(tunnel_poses)
            failed = tunnel_failed
    if failed and any(obs[4] in (0, 1) for obs in solver_pb.side_obstacles):
        # Phase 1A S4 Rescue 1: cosmetic board-level silkscreen text/graphics (side codes 0/1) must
        # never prevent a real IC/component from legalizing (hard obstacles use side codes 2/3).
        hard_only_pb = copy.copy(solver_pb)
        hard_only_pb.side_obstacles = [obs for obs in solver_pb.side_obstacles if obs[4] not in (0, 1)]
        rescue_core = problem.rust_problem(hard_only_pb, w_cross=w_cross, w_reg=w_reg)
        rescue_core.set_positions(start_poses)
        rescue_failed = rescue_core.legalize(retry_step, max(diag, 100.0), sorted(set(failed)))
        if len(rescue_failed) < len(failed):
            core = rescue_core
            solver_pb = hard_only_pb
            failed = rescue_failed
    if failed and hasattr(core, "anneal_soft_tunnel"):
        # Phase 1A S4 Rescue 2: short overlap-resolving soft_tunnel + fine re-legalization (failed parts first)
        # so a 1-2 part S4 collision does not force S5 SA to skip completely.
        rescue_poses = core.positions()
        core.anneal_soft_tunnel(min(25_000, max(8_000, 300 * movable)), seed ^ 0x54_52_45, max(diag * 0.2, 2.0), 0.25)
        rf2 = core.legalize(0.10, max(diag, 100.0), sorted(set(failed)))
        if len(rf2) < len(failed):
            failed = rf2
        else:
            core.set_positions(rescue_poses)
    if failed and any(solver_pb.domain_hard):
        # Wave 2 S4 Rescue: if a rigid room boundary prevented legalization, relax hard rooms to elastic.
        relaxed_pb = copy.copy(solver_pb)
        relaxed_pb.domain_hard = [False] * len(solver_pb.domain_hard)
        relaxed_core = problem.rust_problem(relaxed_pb, w_cross=w_cross, w_reg=w_reg)
        relaxed_core.set_positions(start_poses)
        rel_failed = relaxed_core.legalize(legalize_step, max(diag, 100.0), eff_priority)
        if rel_failed:
            relaxed_core.set_positions(start_poses)
            rel_failed = relaxed_core.legalize(retry_step, max(diag, 100.0), sorted(set(rel_failed)))
        if len(rel_failed) < len(failed):
            core = relaxed_core
            solver_pb = relaxed_pb
            failed = rel_failed
    after_legalize = core.cost()
    timings["s4"] = round(time.monotonic() - t, 2)
    t = time.monotonic()
    iters = min(SA_MAX_MOVES, max(SA_MIN_MOVES, SA_MOVES_PER_PART * movable)) // budget_divisor
    sa = core.anneal(iters, seed, max(diag * 0.15, 1.0), 0.05) if not failed else {"skipped": "illegal start"}
    rail_snapped = core.rail_snap_pass() if (not failed and hasattr(core, "rail_snap_pass")) else 0
    if isinstance(sa, dict):
        sa["rail_snapped"] = rail_snapped
        if soft_tunnel_stats is not None:
            sa["soft_tunnel"] = soft_tunnel_stats
    timings["s5"] = round(time.monotonic() - t, 2)
    illegal = core.illegal_parts()
    placed = problem.apply(pb, rigid.expand(pb, core.positions(), retained, macros) if macros else core.positions())
    findings = legality.check(placed, fixed=set(pb.fixed))
    th_findings = [f for f in findings if not f.fixed and f.detail.startswith("thru_hole_pads:")]
    if th_findings and not failed and not illegal and "F" in pb.sides.values() and "B" in pb.sides.values():
        placed, core, findings = _resolve_movable_th_collisions(
            placed, pb, solver_pb, core, retained, macros, diag, th_findings, findings
        )
    if not failed and not illegal:
        placed, core, findings = _resolve_edge_copper_clearances(
            placed, pb, solver_pb, core, retained, macros, diag, findings
        )
        placed, core, findings = _resolve_mask_aperture_collisions(
            placed, pb, solver_pb, core, retained, macros, diag, findings
        )
        placed, core, findings = _resolve_hv_clearances(
            placed, pb, solver_pb, core, retained, macros, findings
        )
        placed, core, findings = _resolve_silk_graphic_overlaps(
            placed, pb, solver_pb, core, retained, macros, findings
        )
    violations = sum(not finding.fixed for finding in findings)
    info = {
        "mode": mode, "side_policy": side_policy, "seed": seed, "movable": movable,
        "fixed": pb.fixed, "decap_affinities": len(pb.affinities) - pb.local_block_links,
        "local_block_links": pb.local_block_links, "s3": s3_info,
        "s4_failed": [solver_pb.refs[i] for i in failed], "s4_retries": retries,
        "s4_step_mm": legalize_step, "s4_retry_step_mm": retry_step,
        "cost_after_s4": after_legalize, "s5": sa, "cost_final": core.cost(),
        "illegal_after_s5": [solver_pb.refs[i] for i in illegal], "strict_violations": violations, "timings": timings,
        "seconds_s0_s5": round(time.monotonic() - t0, 2),
    }
    if macros:
        corridor_info = rigid.corridors(placed, macros)
        if not (failed or illegal or violations):
            placed, corridor_info = rigid.clear_blockers(placed, macros, set(pb.fixed), intent, corridor_info,
                                                          max_trials=MAX_CORRIDOR_TRIALS)
            if corridor_info["moved"]:
                poses = core.positions()
                moved = set(corridor_info["moved"])
                core.set_positions([(*placed.fp(ref).position, pose[2]) if ref in moved else pose
                                    for ref, pose in zip(solver_pb.refs, poses, strict=True)])
                info["cost_final"] = core.cost()
        info["rigid_macros"] = {"members": [[p.ref for p in m.parts] for m in macros.values()],
                                "corridors": corridor_info}
        info["seconds_s0_s5"] = round(time.monotonic() - t0, 2)
    info["iteration_budget"] = {"analytical": analytical.MAX_ITERS // budget_divisor, "annealing": iters}
    return placed, info


def _resolve_movable_th_collisions(placed, pb, solver_pb, core, retained, macros, diag, th_findings, findings):
    idx_by_ref = {ref: idx for idx, ref in enumerate(solver_pb.refs)}
    member_to_anchor = {p.ref: pb.refs[anchor] for anchor, m in (macros or {}).items() for p in m.parts}
    max_clear = max([0.15, float(pb.board.rules.get("min_clearance") or 0.0),
                     *(float(nc.clearance or 0.0) for nc in pb.board.netclasses)])

    def _relocate_side(cur_placed, cur_core, cur_th_findings, side_to_move: str, side_holes: list):
        targets = sorted({
            member_to_anchor.get(r, r)
            for f in cur_th_findings if not f.fixed and f.detail.startswith("thru_hole_pads:")
            for r in f.refs if r not in pb.fixed and pb.sides.get(r) == side_to_move
        })
        if not targets or not all(r in idx_by_ref for r in targets):
            return cur_placed, cur_core, False
        poses_now = cur_core.positions()
        target_idxs = [idx_by_ref[r] for r in targets]
        move_set = set(target_idxs)
        new_parts = [
            (*part[:5], idx not in move_set, part[6] if idx in move_set else False, *poses_now[idx])
            for idx, part in enumerate(solver_pb.parts)
        ]
        fix_pb = copy.copy(solver_pb)
        fix_pb.parts = new_parts
        fix_pb.holes = list(solver_pb.holes) + side_holes
        fix_core = problem.rust_problem(fix_pb, w_cross=W_CROSS)
        if fix_core.legalize(LEGALIZE_STEP_MM / 2, diag, target_idxs):
            return cur_placed, cur_core, False
        fixed_poses = fix_core.positions()
        cur_core.set_positions(fixed_poses)
        next_placed = problem.apply(pb, rigid.expand(pb, fixed_poses, retained, macros) if macros else fixed_poses)
        return next_placed, cur_core, True

    def _side_holes(cur_placed, cur_th_findings, side_to_move: str, pass_idx: int) -> list:
        opp = "F" if side_to_move == "B" else "B"
        lmap = legality.copper_layer_map(cur_placed)
        base_margin = max(0.25, max_clear + 0.15) + pass_idx * 0.10
        holes = [
            ring for fp in cur_placed.footprints
            if fp.side == opp
            for ring in legality.thru_hole_hole_rings(fp, margin_mm=base_margin, layer_map=lmap)
        ]
        overhangs = [
            legality.thru_hole_overhang_mm(cur_placed.fp(owner))
            for f in cur_th_findings
            if not f.fixed and f.detail.startswith("thru_hole_pads:")
            and (owner := f.detail.split(":", 1)[1]) not in pb.fixed
            and pb.sides.get(owner) == side_to_move
        ]
        if overhangs:
            margin = max(base_margin, 0.20 + max(overhangs))
            for fp in cur_placed.footprints:
                if fp.side == opp:
                    holes.extend(
                        legality.thru_hole_hole_rings(fp, margin_mm=margin, thru_hole_only=False, layer_map=lmap)
                    )
        # Also block the full courtyard of any opposite-side part directly hit by a movable TH part's pads.
        hit_opp = {
            r for f in cur_th_findings
            if not f.fixed and f.detail.startswith("thru_hole_pads:")
            for r in f.refs if pb.sides.get(r) == opp
        }
        for r_opp in sorted(hit_opp):
            poly = legality.courtyard_polygon(cur_placed.fp(r_opp))
            if poly is not None and not poly.is_empty:
                grown = poly.buffer(base_margin)
                geoms = [grown] if grown.geom_type == "Polygon" else list(getattr(grown, "geoms", ()))
                for g in geoms:
                    if not g.is_empty:
                        holes.append([(round(x, 6), round(y, 6)) for x, y in list(g.exterior.coords)[:-1]])
        return holes

    for pass_idx in range(2):
        if not th_findings:
            break
        moved_any = False
        for side_to_move in ("B", "F"):
            if not th_findings:
                break
            side_holes = _side_holes(placed, th_findings, side_to_move, pass_idx)
            if not side_holes:
                continue
            placed, core, moved_side = _relocate_side(placed, core, th_findings, side_to_move, side_holes)
            if moved_side:
                moved_any = True
                findings = legality.check(placed, fixed=set(pb.fixed))
                th_findings = [f for f in findings if not f.fixed and f.detail.startswith("thru_hole_pads:")]
        if not moved_any:
            break
    return placed, core, findings


def _resolve_edge_copper_clearances(placed, pb, solver_pb, core, retained, macros, diag, findings):
    edge_findings = [
        f for f in findings
        if not f.fixed and f.kind == "outside_outline" and f.detail.startswith("copper_edge_clearance:")
    ]
    if not edge_findings:
        return placed, core, findings
    edge_clear = float(pb.board.rules.get("copper_edge_clearance") or 0.0)
    if edge_clear <= 0:
        return placed, core, findings
    idx_by_ref = {ref: idx for idx, ref in enumerate(solver_pb.refs)}
    member_to_anchor = {p.ref: pb.refs[anchor] for anchor, m in (macros or {}).items() for p in m.parts}
    inset_outers: list[list[tuple[float, float]]] = []
    for ring in solver_pb.outers:
        shrunk = Polygon(ring).buffer(-(edge_clear + 0.05))
        if shrunk.is_empty:
            continue
        geoms = [shrunk] if shrunk.geom_type == "Polygon" else list(getattr(shrunk, "geoms", ()))
        for poly in geoms:
            if not poly.is_empty and poly.area > 0:
                inset_outers.append([(round(x, 6), round(y, 6)) for x, y in list(poly.exterior.coords)[:-1]])
    if not inset_outers:
        return placed, core, findings
    targets = sorted({member_to_anchor.get(r, r) for f in edge_findings for r in f.refs if r not in pb.fixed}, key=str)
    if not targets or not all(r in idx_by_ref for r in targets):
        return placed, core, findings
    poses_now = core.positions()
    target_idxs = [idx_by_ref[r] for r in targets]
    move_set = set(target_idxs)
    new_parts = [
        (*part[:5], idx not in move_set, part[6] if idx in move_set else False, *poses_now[idx])
        for idx, part in enumerate(solver_pb.parts)
    ]
    fix_pb = copy.copy(solver_pb)
    fix_pb.parts = new_parts
    fix_pb.outers = inset_outers
    fix_core = problem.rust_problem(fix_pb, w_cross=W_CROSS)
    if fix_core.legalize(LEGALIZE_STEP_MM / 2, diag, target_idxs):
        return placed, core, findings
    fixed_poses = fix_core.positions()
    core.set_positions(fixed_poses)
    next_placed = problem.apply(pb, rigid.expand(pb, fixed_poses, retained, macros) if macros else fixed_poses)
    return next_placed, core, legality.check(next_placed, fixed=set(pb.fixed))


def _resolve_mask_aperture_collisions(placed, pb, solver_pb, core, retained, macros, diag, findings):
    """Relocate movable footprints whose pads land on free-standing same-side solder-mask apertures."""
    mask_findings = [
        f for f in findings
        if not f.fixed and f.kind == "keepout" and f.detail.startswith("mask_aperture:")
    ]
    if not mask_findings:
        return placed, core, findings
    mask_obs = legality.board_mask_obstacles(placed, set(pb.fixed))
    if not mask_obs:
        return placed, core, findings
    idx_by_ref = {ref: idx for idx, ref in enumerate(solver_pb.refs)}
    member_to_anchor = {p.ref: pb.refs[anchor] for anchor, m in (macros or {}).items() for p in m.parts}
    for side in ("F", "B"):
        side_findings = [f for f in mask_findings if f.side == side]
        if not side_findings:
            continue
        targets = sorted({
            member_to_anchor.get(r, r) for f in side_findings for r in f.refs
            if r not in pb.fixed and pb.sides.get(r) == side
        })
        if not targets or not all(r in idx_by_ref for r in targets):
            continue
        side_holes = []
        for _uid, ms, poly in mask_obs:
            if ms != side:
                continue
            x0, y0, x1, y1 = poly.bounds
            m = 0.02
            side_holes.append([
                (round(x0 - m, 6), round(y0 - m, 6)),
                (round(x1 + m, 6), round(y0 - m, 6)),
                (round(x1 + m, 6), round(y1 + m, 6)),
                (round(x0 - m, 6), round(y1 + m, 6)),
            ])
        if not side_holes:
            continue
        poses_now = core.positions()
        target_idxs = [idx_by_ref[r] for r in targets]
        # Pass 1: relocate only offending parts; Pass 2 fallback: let same-side movable neighbors yield.
        resolved_poses = None
        for allow_neighbors in (False, True):
            if allow_neighbors:
                move_set = {
                    idx for idx, part in enumerate(solver_pb.parts)
                    if not part[5] and pb.sides.get(solver_pb.refs[idx]) == side
                }
            else:
                move_set = set(target_idxs)
            new_parts = [
                (*part[:5], idx not in move_set, part[6] if idx in move_set else False, *poses_now[idx])
                for idx, part in enumerate(solver_pb.parts)
            ]
            fix_pb = copy.copy(solver_pb)
            fix_pb.parts = new_parts
            fix_pb.holes = list(solver_pb.holes) + side_holes
            fix_core = problem.rust_problem(fix_pb, w_cross=W_CROSS)
            step = LEGALIZE_STEP_MM if allow_neighbors else LEGALIZE_STEP_MM / 2
            failed_m = fix_core.legalize(step, diag, target_idxs)
            if failed_m and allow_neighbors:
                fix_core.set_positions(poses_now)
                failed_m = fix_core.legalize(LEGALIZE_STEP_MM / 2, diag, sorted(set(target_idxs) | set(failed_m)))
            if not failed_m:
                if allow_neighbors:
                    fix_core.anneal(min(25_000, max(8_000, 400 * len(move_set))), 7, max(diag * 0.05, 0.5), 0.05)
                if not fix_core.illegal_parts():
                    resolved_poses = fix_core.positions()
                    break
        if resolved_poses is None:
            continue
        core.set_positions(resolved_poses)
        placed = problem.apply(pb, rigid.expand(pb, resolved_poses, retained, macros) if macros else resolved_poses)
        findings = legality.check(placed, fixed=set(pb.fixed))
        mask_findings = [
            f for f in findings
            if not f.fixed and f.kind == "keepout" and f.detail.startswith("mask_aperture:")
        ]
    return placed, core, findings


def _resolve_hv_clearances(placed, pb, solver_pb, core, retained, macros, findings):
    """Nudge any movable part that violates DRU/netclass HV pad-to-pad clearance against fixed or movable neighbors."""
    clr_guard = domains.make_clearance_guard(placed)
    if clr_guard is None or macros:
        return placed, core, findings
    idx_by_ref = {ref: idx for idx, ref in enumerate(solver_pb.refs)}
    dom_regions = domains.ref_regions(placed, set(pb.fixed))
    offenders = [
        fp for fp in placed.footprints
        if fp.ref not in pb.fixed and not fp.locked and fp.ref in idx_by_ref and not clr_guard(placed, (fp,))
    ]
    if not offenders:
        return placed, core, findings
    poses_now = list(core.positions())
    moved_any = False
    for fp in offenders:
        ox, oy, orot = fp.x, fp.y, fp.rotation
        idx = idx_by_ref[fp.ref]
        found = False
        for radius in (0.6, 1.1, 1.6, 2.2, 3.0, 4.0):
            for k in range(16):
                ang = (2.0 * math.pi * k) / 16.0
                nx = round(ox + radius * math.cos(ang), 4)
                ny = round(oy + radius * math.sin(ang), 4)
                fp.x, fp.y = nx, ny
                if (
                    domains.footprints_in_domains((fp,), dom_regions)
                    and clr_guard(placed, (fp,))
                    and not any(not f.fixed for f in legality.check(placed, fixed=set(pb.fixed)))
                ):
                    poses_now[idx] = (nx, ny, poses_now[idx][2])
                    found = True
                    moved_any = True
                    break
            if found:
                break
        if not found:
            fp.x, fp.y, fp.rotation = ox, oy, orot
    if moved_any:
        core.set_positions(poses_now)
        findings = legality.check(placed, fixed=set(pb.fixed))
    return placed, core, findings


def _resolve_silk_graphic_overlaps(placed, pb, solver_pb, core, retained, macros, findings):
    """Nudge any movable part whose own-side F.SilkS/B.SilkS graphics or pads clip neighbor silk outlines."""
    silk_clr = float(placed.rules.get("silk_clearance") or 0.0)
    if macros:
        return placed, core, findings
    idx_by_ref = {ref: idx for idx, ref in enumerate(solver_pb.refs)}
    dom_regions = domains.ref_regions(placed, set(pb.fixed))
    clr_guard = domains.make_clearance_guard(placed)
    fixed_set = set(pb.fixed)
    offenders = [
        fp for fp in placed.footprints
        if fp.ref not in pb.fixed and not fp.locked and fp.ref in idx_by_ref
        and decap.silk_graphic_overlap(placed, fp, silk_clr, fixed=fixed_set)
    ]
    if not offenders:
        return placed, core, findings
    poses_now = list(core.positions())
    moved_any = False
    for fp in offenders:
        if not decap.silk_graphic_overlap(placed, fp, silk_clr, fixed=fixed_set):
            continue
        ox, oy, orot = fp.x, fp.y, fp.rotation
        idx = idx_by_ref[fp.ref]
        found = False
        for radius in (0.25, 0.45, 0.70, 1.0, 1.4, 2.0):
            for k in range(16):
                ang = (2.0 * math.pi * k) / 16.0
                nx = round(ox + radius * math.cos(ang), 4)
                ny = round(oy + radius * math.sin(ang), 4)
                fp.x, fp.y = nx, ny
                if (
                    not decap.silk_graphic_overlap(placed, fp, silk_clr, fixed=fixed_set)
                    and domains.footprints_in_domains((fp,), dom_regions)
                    and (clr_guard is None or clr_guard(placed, (fp,)))
                    and not any(not f.fixed for f in legality.check(placed, fixed=set(pb.fixed)))
                ):
                    poses_now[idx] = (nx, ny, poses_now[idx][2])
                    found = True
                    moved_any = True
                    break
            if found:
                break
        if not found:
            fp.x, fp.y, fp.rotation = ox, oy, orot
    if moved_any:
        core.set_positions(poses_now)
        findings = legality.check(placed, fixed=set(pb.fixed))
    return placed, core, findings


def _solve(board, *, side_policy: str, mode: str, seed: int, intent: dict | None, floorplan: bool,
           reserve: bool = False, rigid_blocks: bool = False, budget_divisor: int = 1,
           w_reg: float | None = None, w_cross_override: float | None = None,
           soft_overlap_phase: bool = True, precision_terms: bool = True,
           sa_flags: dict | None = None, room_plan=None) -> tuple:
    """S1 to S5.  ``best`` (default) runs both global stages and keeps the legal result of lower cost.

    DG-F1 evidence: the analytical start won on ecc83 and pic_programmer, the
    greedy start on royalblue and StickHub (where S3's clusters left no room for
    the last parts), so neither is dropped; each run reports both.
    """
    if mode != "best":
        return _solve_one(board, side_policy=side_policy, mode=mode, seed=seed, intent=intent,
                          floorplan=floorplan, reserve=reserve, rigid_blocks=rigid_blocks,
                          budget_divisor=budget_divisor, w_reg=w_reg,
                          w_cross_override=w_cross_override, soft_overlap_phase=soft_overlap_phase,
                          precision_terms=precision_terms, sa_flags=sa_flags, room_plan=room_plan)
    t0 = time.monotonic()
    results = [(m, *_solve_one(board, side_policy=side_policy, mode=m, seed=seed, intent=intent,
                               floorplan=floorplan, reserve=reserve, rigid_blocks=rigid_blocks,
                               budget_divisor=budget_divisor, w_reg=w_reg,
                               w_cross_override=w_cross_override, soft_overlap_phase=soft_overlap_phase,
                               precision_terms=precision_terms, sa_flags=sa_flags, room_plan=room_plan))
               for m in MODES]

    def rank(item):
        _m, cand_board, info = item
        if intent:
            fm = _floorplan_metrics(cand_board, intent)
            return (*_legality_key(info), bool(rigid_blocks and not info.get("rigid_macros")),
                    -round(fm["placement_pro_score"], 2), info["cost_final"]["total"])
        return (*_legality_key(info), bool(rigid_blocks and not info.get("rigid_macros")), info["cost_final"]["total"])

    mode, placed, info = min(results, key=rank)
    info = dict(info)
    info["mode"] = f"best:{mode}"
    info["candidates"] = {m: {"cost": i["cost_final"], "illegal": i["illegal_after_s5"], "s4_failed": i["s4_failed"],
                              "seconds": i["seconds_s0_s5"]} for m, _p, i in results}
    info["seconds_s0_s5"] = round(time.monotonic() - t0, 2)
    return placed, info


def _run_floorplan_candidate(args: tuple) -> tuple[str, object, dict]:
    """Worker for parallel P7-deterministic floorplan candidate evaluation (GIL released in Rust)."""
    name, board, side_policy, mode, seed, intent, use_blocks, reserve, rigid_blocks, budget = args[:10]
    r_plan = args[10] if len(args) > 10 else None
    extra_kw = {"room_plan": r_plan} if r_plan is not None else {}
    placed, info = _solve(
        board.copy(),
        side_policy=side_policy,
        mode=mode,
        seed=seed,
        intent=intent,
        floorplan=use_blocks,
        reserve=reserve,
        rigid_blocks=rigid_blocks,
        **budget,
        **extra_kw,
    )
    return name, placed, info


_ORIGINAL_SOLVE = _solve


def solve(board, *, side_policy: str = "expert", mode: str = "best", seed: int = 0,
          intent: dict | None = None, floorplan: bool = False, parallel: bool = True,
          restarts: int | None = None, w_reg: float | None = None,
          w_cross_override: float | None = None, soft_overlap_phase: bool = True,
          precision_terms: bool = True, sa_flags: dict | None = None,
          floorplan_rooms: str = "auto", return_trial_pool: bool = False,
          trial_pool_k: int | None = None) -> tuple:
    """Place the board, comparing independent floorplan candidates when requested."""
    t0 = time.monotonic()
    original = board
    board, anchors = mechanical.anchor(board, intent or {})
    use_floorplan = bool(floorplan and intent)
    boxes = {fp.ref: problem.local_box(fp) for fp in board.footprints}
    exits = escape.envelopes(board, intent or {}, boxes)

    def measure(candidate):
        flipped = {fp.ref for fp in candidate.footprints if fp.side != board.fp(fp.ref).side}
        return escape.audit(candidate, exits, flipped=flipped)

    selected = escape.select_reservations(exits) if use_floorplan else {}
    fixed_guess = problem.fixed_parts(board, intent)
    movable_est = sum(1 for fp in board.footprints if fp.ref not in fixed_guess and not fp.locked)
    active_room_plan = (
        rooms.plan(board, intent, set(fixed_guess))
        if (use_floorplan and floorplan_rooms != "off")
        else None
    )
    apron_only_plan = (
        rooms.RoomPlan(
            rooms=[],
            member_to_room={},
            bridge_refs={},
            bridge_polys={},
            inter_isolation={},
            ic_aprons=dict(active_room_plan.ic_aprons),
            source="apron_only",
        )
        if (
            active_room_plan is not None
            and active_room_plan.rooms
            and active_room_plan.ic_aprons
            and floorplan_rooms != "on"
        )
        else None
    )
    modes = []
    if use_floorplan:
        modes.append(("blocks", True, False))
        if blocks.has_rigid_macro_candidates(intent):
            modes.append(("rigid", True, False))
        if selected:
            modes.extend([("reserve", False, True), ("combined", True, True)])
        if active_room_plan is not None:
            modes.append(("rooms", True, False))
            if selected:
                modes.append(("rooms_reserve", True, True))
        if apron_only_plan is not None:
            modes.append(("aprons", True, False))
    # Phase 1A: Never starve SA on large (>= 175 movable) boards by dividing SA budget by 4;
    # instead drop redundant variants and keep full/high SA depth.
    if len(modes) >= 3 and movable_est >= 175:
        keep_names = (
            {"blocks", "rigid", "combined", "rooms", "rooms_reserve", "aprons"}
            if selected
            else {"blocks", "rigid", "rooms", "aprons"}
        )
        modes = [m for m in modes if m[0] in keep_names]
        divisor = 2 if movable_est >= 400 else 1
    else:
        divisor = 1
    budget = {"budget_divisor": divisor}
    if w_reg is not None:
        budget["w_reg"] = w_reg
    if w_cross_override is not None:
        budget["w_cross_override"] = w_cross_override
    if not soft_overlap_phase:
        budget["soft_overlap_phase"] = False
    if not precision_terms:
        budget["precision_terms"] = False
    if sa_flags is not None:
        budget["sa_flags"] = dict(sa_flags)

    def blocked_exits(escape_audit):
        return {(r["ref"], r["pin"], r["net"]) for r in escape_audit.get("blocked", [])}

    def refine_decap(cand, cand_info, cand_audit, cand_room_plan=None):
        if not use_floorplan:
            return cand, cand_audit, None
        rm = cand_info.get("rigid_macros") or {}
        if any(_legality_key(cand_info)):
            return cand, cand_audit, None
        rigid_members = {r for group in rm.get("members", []) for r in group}
        refine_fixed = set(cand_info["fixed"]) | rigid_members
        blocked = blocked_exits(cand_audit)

        def preserve(board_state):
            return blocked_exits(measure(board_state)) <= blocked

        cand, ref_report = decap.refine(
            cand, intent, refine_fixed, max_trials=480, preserve_escapes=preserve, room_plan=cand_room_plan,
        )
        cand, esd_report = decap.refine_esd(cand, intent, refine_fixed, max_trials=160, preserve_escapes=preserve)
        if esd_report["moved"]:
            ref_report = {**ref_report, "esd_refinement": esd_report}
        if ref_report["moved"] or esd_report["moved"]:
            cand_audit = measure(cand)
            cand_info["cost_final_stage"] = "before_decap_refinement"
            ref_report["output_metrics"] = _floorplan_metrics(cand, intent)
        return cand, cand_audit, ref_report

    eff_restarts = (
        restarts
        if restarts is not None
        else (2 if (use_floorplan and movable_est < 175 and _solve is _ORIGINAL_SOLVE) else 1)
    )
    specs = [("baseline", False, False, False, seed)] + [
        (name, use_blocks, reserve, name == "rigid", seed) for name, use_blocks, reserve in modes
    ]
    extra_mode_names: list[tuple[str, bool, bool]] = []
    if use_floorplan and eff_restarts >= 2:
        for r_idx in range(2, int(eff_restarts) + 1):
            seed_r = seed + 17 * (r_idx - 1)
            sfx = f"_s{r_idx}"
            specs.append((f"baseline{sfx}", False, False, False, seed_r))
            extra_mode_names.append((f"baseline{sfx}", False, False))
            specs.append((f"blocks{sfx}", True, False, False, seed_r))
            extra_mode_names.append((f"blocks{sfx}", True, False))
            if selected:
                specs.append((f"combined{sfx}", True, True, False, seed_r))
                extra_mode_names.append((f"combined{sfx}", True, True))
            if active_room_plan is not None:
                specs.append((f"rooms{sfx}", True, False, False, seed_r))
                extra_mode_names.append((f"rooms{sfx}", True, False))
                if selected and r_idx == 2:
                    specs.append((f"rooms_reserve{sfx}", True, True, False, seed_r))
                    extra_mode_names.append((f"rooms_reserve{sfx}", True, True))
    def _plan_for_variant(v_name: str):
        if v_name.startswith("rooms"):
            return active_room_plan
        if v_name.startswith("aprons"):
            return apron_only_plan
        return None

    workers = 1
    use_pool = (
        parallel
        and len(specs) > 1
        and movable_est >= PARALLEL_MIN_MOVABLE
        and _solve is _ORIGINAL_SOLVE
        and (os.cpu_count() or 1) > 1
    )
    solved_by_name: dict[str, tuple] = {}
    if use_pool:
        workers = min(len(specs), os.cpu_count() or 1, max(PARALLEL_MAX_WORKERS, min(len(specs), 7)))
        payloads = [
            (
                name, board, side_policy, mode, s_seed, intent, use_blocks, reserve, is_rigid, dict(budget),
                _plan_for_variant(name),
            )
            for name, use_blocks, reserve, is_rigid, s_seed in specs
        ]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for name, cand_b, cand_i in pool.map(_run_floorplan_candidate, payloads):
                solved_by_name[name] = (cand_b, cand_i)
    if not solved_by_name:
        for name, use_blocks, reserve, is_rigid, s_seed in specs:
            vp = _plan_for_variant(name)
            r_kw = {"room_plan": vp} if vp is not None else {}
            if name.startswith("baseline"):
                solved_by_name[name] = _solve(
                    board, side_policy=side_policy, mode=mode, seed=s_seed, intent=intent,
                    floorplan=False, **budget,
                )
            else:
                solved_by_name[name] = _solve(
                    board, side_policy=side_policy, mode=mode, seed=s_seed, intent=intent,
                    floorplan=use_blocks, reserve=reserve, rigid_blocks=is_rigid, **budget, **r_kw,
                )

    placed, info = solved_by_name["baseline"]
    variant = "baseline"
    audit = measure(placed)
    comparisons = {}
    tail_refinement = None
    all_candidates: list[dict] = []
    if use_floorplan:
        placed, audit, tail_refinement = refine_decap(placed, info, audit)
        baseline, baseline_info = placed, info
        base_metrics = _floorplan_metrics(baseline, intent)
        rank = _floorplan_rank(baseline_info, base_metrics, audit, baseline_metrics=base_metrics)
        all_candidates.append({
            "name": "baseline",
            "board": baseline,
            "info": baseline_info,
            "audit": audit,
            "metrics": base_metrics,
            "rank": rank,
            "tail_refinement": tail_refinement,
        })
        force_rooms = floorplan_rooms == "on" and active_room_plan is not None
        for name, _use_blocks, _reserve in list(modes) + extra_mode_names:
            other, other_info = solved_by_name[name]
            other_audit = measure(other)
            other_refinement = None
            cand_rp = _plan_for_variant(name)
            if not (name == "rigid" and not other_info.get("rigid_macros")):
                other, other_audit, other_refinement = refine_decap(other, other_info, other_audit, cand_rp)
            guard = _compare_floorplans(
                other, other_info, baseline, baseline_info, intent,
                base_metrics=base_metrics, candidate_audit=other_audit, baseline_audit=audit,
            )
            other_rank = _floorplan_rank(other_info, guard["candidate"], other_audit, baseline_metrics=base_metrics)
            comparisons[name] = {**guard, "clear_exits": other_audit["clear"],
                                 "strict_violations": other_info["strict_violations"],
                                 "seconds_s0_s5": other_info["seconds_s0_s5"],
                                 "decap_refinement": other_refinement}
            if name == "rigid":
                comparisons[name]["rigid_macros"] = other_info.get("rigid_macros")
                if not other_info.get("rigid_macros"):
                    continue
            all_candidates.append({
                "name": name,
                "board": other,
                "info": other_info,
                "audit": other_audit,
                "metrics": guard["candidate"],
                "rank": other_rank,
                "tail_refinement": other_refinement,
            })
            if force_rooms and name.startswith("rooms"):
                if _legality_key(other_info) <= _legality_key(baseline_info) and (
                    not variant.startswith("rooms") or other_rank < rank
                ):
                    variant, placed, info, audit, rank, tail_refinement = (
                        name, other, other_info, other_audit, other_rank, other_refinement
                    )
            elif not force_rooms and not guard["use_baseline"] and other_rank < rank:
                variant, placed, info, audit, rank, tail_refinement = (
                    name, other, other_info, other_audit, other_rank, other_refinement
                )

    def _finalize_candidate(cand_variant: str, cand_placed, cand_info: dict, cand_audit: dict, cand_tail):
        cand_res_used = cand_variant.startswith(("reserve", "combined", "rooms_reserve"))
        cand_room_plan = _plan_for_variant(cand_variant)
        congestion_refinement = None
        passive_alignment = None
        orderliness_polish = None
        rigid_macros = cand_info.get("rigid_macros") or {}
        if use_floorplan and not any(_legality_key(cand_info)):
            cand_placed, cand_audit, congestion_refinement = _refine_congestion(
                cand_placed, cand_info, cand_audit, intent=intent, variant=cand_variant,
                reservations_used=cand_res_used, seed=seed, measure=measure, t0=t0,
                sa_flags=sa_flags, room_plan=cand_room_plan,
            )
            if congestion_refinement and congestion_refinement["accepted_rounds"] > 0:
                cand_info.setdefault("cost_final_stage", "before_congestion_refinement")
            rigid_members = {r for group in rigid_macros.get("members", []) for r in group}
            refine_fixed = set(cand_info["fixed"]) | rigid_members
            blocked = blocked_exits(cand_audit)
            # Precompute world-space exit corridor bounding boxes so align_passives only runs escape.audit
            # when a moved passive's old or new box actually enters an IC's escape zone.
            from ..geometry import transform as _xf

            flipped_ic = {fp.ref for fp in cand_placed.footprints if fp.side != board.fp(fp.ref).side}
            exit_boxes = []
            for ic_ref, row in exits.items():
                ic_fp = cand_placed.fp(ic_ref)
                if not row:
                    continue
                mirror = -1.0 if ic_ref in flipped_ic else 1.0
                pts = [_xf((pt[0], pt[1] * mirror), ic_fp.position, ic_fp.rotation) for e in row for pt in (e.start, e.end)]
                pad_m = max(max(e.width, e.via_space) for e in row) + 0.5
                exit_boxes.append((
                    min(p[0] for p in pts) - pad_m,
                    min(p[1] for p in pts) - pad_m,
                    max(p[0] for p in pts) + pad_m,
                    max(p[1] for p in pts) + pad_m,
                    ic_fp.side,
                ))

            def preserve_align(board_state, moved_boxes=None):
                if moved_boxes is not None and exit_boxes:
                    touches_exit = False
                    for mx0, my0, mx1, my1, mside in moved_boxes:
                        for ex0, ey0, ex1, ey1, eside in exit_boxes:
                            if mside == eside and mx0 <= ex1 and mx1 >= ex0 and my0 <= ey1 and my1 >= ey0:
                                touches_exit = True
                                break
                        if touches_exit:
                            break
                    if not touches_exit:
                        return True
                return blocked_exits(measure(board_state)) <= blocked

            cand_placed, passive_alignment = decap.align_passives(
                cand_placed, intent, refine_fixed, preserve_escapes=preserve_align,
                max_trials=max(700, 5 * movable_est), extend=True, room_plan=cand_room_plan,
            )
            if passive_alignment["moved"]:
                cand_audit = measure(cand_placed)
                blocked = blocked_exits(cand_audit)
                pol_cand, pol_decap = decap.refine(
                    cand_placed, intent, refine_fixed, preserve_escapes=preserve_align, room_plan=cand_room_plan,
                )
                if pol_decap["moved"]:
                    pol_cand, pol_align = decap.align_passives(
                        pol_cand, intent, refine_fixed, preserve_escapes=preserve_align,
                        max_trials=200, extend=True, seed_moved=set(pol_decap["moved"]),
                        room_plan=cand_room_plan,
                    )
                    pol_metrics = _floorplan_metrics(pol_cand, intent)
                    cur_metrics = _floorplan_metrics(cand_placed, intent)
                    if (pol_metrics["crossings"] <= cur_metrics["crossings"]
                            and (pol_metrics["decap_median_mm"] or 0.0) <= (cur_metrics["decap_median_mm"] or math.inf)
                            and (pol_metrics["all_decap_p90_mm"] or 0.0) <= (cur_metrics["all_decap_p90_mm"] or math.inf)):
                        cand_placed = pol_cand
                        cand_audit = measure(cand_placed)
                        passive_alignment["post_decap_polish"] = {
                            "decap_moved": pol_decap["moved"],
                            "align_moved": pol_align["moved"],
                        }
                cand_info.setdefault("cost_final_stage", "before_passive_alignment")
                passive_alignment["output_metrics"] = _floorplan_metrics(cand_placed, intent)
            blocked = blocked_exits(cand_audit)
            cand_placed, orderliness_polish = decap.polish_orderliness(
                cand_placed, intent, refine_fixed, preserve_escapes=preserve_align, room_plan=cand_room_plan,
            )
            if orderliness_polish["moved"]:
                cand_audit = measure(cand_placed)
                cand_info.setdefault("cost_final_stage", "before_orderliness_polish")
                orderliness_polish["output_metrics"] = _floorplan_metrics(cand_placed, intent)
        cand_info["pathfinder"] = congestion.summary(cand_placed)
        cand_info["congestion_refinement"] = congestion_refinement
        cand_info["passive_alignment"] = passive_alignment
        cand_info["orderliness_polish"] = orderliness_polish
        cand_info["floorplan"] = {
            "requested": use_floorplan, "reservations_used": cand_res_used,
            "reserved_pad_count": sum(map(len, selected.values())) if cand_res_used else 0,
            "selected_variant": cand_variant, "quality_guard": comparisons.get(cand_variant),
            "comparisons": comparisons, "escape": cand_audit, "iteration_budget_divisor": divisor,
            "parallel_workers": workers,
            "rooms_plan_available": bool(active_room_plan),
            "rooms": cand_room_plan.to_summary() if cand_room_plan is not None else None,
            "decap_refinement": cand_tail, "congestion_refinement": congestion_refinement,
            "passive_alignment": passive_alignment,
            "orderliness_polish": orderliness_polish,
        }
        for row in anchors:
            ref = row["ref"]
            cand_placed.fp(ref).locked = original.fp(ref).locked
            cand_info["fixed"][ref] = f"mechanical constraint ({row['mode']})"
        cand_info["mechanical_anchors"] = anchors
        cand_info["effective_restarts"] = eff_restarts
        if restarts is not None and not use_floorplan:
            cand_info["restarts_ignored"] = "restarts only add seeded floorplan variants (floorplan=true with an intent)"
        return cand_placed, cand_info

    placed, info = _finalize_candidate(variant, placed, info, audit, tail_refinement)
    if return_trial_pool and use_floorplan and all_candidates:
        eff_k = int(trial_pool_k) if trial_pool_k is not None else trial_route_k(board, movable_est)
        pool = select_trial_pool(all_candidates, k=eff_k, winner_name=variant)
        finalized_pool: list[dict] = []
        for entry in pool:
            if entry["name"] == variant:
                finalized_pool.append({
                    "name": variant,
                    "family": _variant_family(variant),
                    "board": placed,
                    "info": info,
                    "rank": entry["rank"],
                })
            else:
                fp_b, fp_i = _finalize_candidate(
                    entry["name"], entry["board"], entry["info"], entry["audit"], entry["tail_refinement"],
                )
                fp_i["seconds_s0_s5"] = round(time.monotonic() - t0, 2)
                finalized_pool.append({
                    "name": entry["name"],
                    "family": _variant_family(entry["name"]),
                    "board": fp_b,
                    "info": fp_i,
                    "rank": entry["rank"],
                })
        info["_trial_candidates"] = finalized_pool
    info["seconds_s0_s5"] = round(time.monotonic() - t0, 2)
    return placed, info


def _legality_key(info: dict) -> tuple:
    return info["strict_violations"], len(info["illegal_after_s5"]), len(info["s4_failed"])


def trial_route_k(board, movable: int) -> int:
    """Deterministic Top-K trial pool size from Board IR only (P7)."""
    pins = sum(len(fp.pads) for fp in board.footprints)
    if movable <= 100 and pins <= 450:
        return 3
    if movable <= 180 and pins <= 900:
        return 2
    return 1


def _variant_family(name: str) -> str:
    if name.startswith(("baseline", "blocks")):
        return "blocks"
    if name.startswith(("rooms", "aprons")):
        return "rooms"
    if name.startswith(("combined", "reserve")):
        return "combined"
    if name.startswith("rigid"):
        return "rigid"
    return name


def _pose_signature(board) -> tuple:
    return tuple(
        (fp.ref, round(fp.x, 2), round(fp.y, 2), round(fp.rotation) % 360, fp.side)
        for fp in sorted(board.footprints, key=lambda f: f.ref)
    )


def select_trial_pool(candidates: list[dict], *, k: int, winner_name: str | None = None) -> list[dict]:
    """Assemble a diverse, pose-deduplicated Top-K pool bypassing ``_compare_floorplans`` veto."""
    if not candidates or k <= 0:
        return []
    min_leg = min(_legality_key(c["info"]) for c in candidates)
    eligible = [c for c in candidates if _legality_key(c["info"]) == min_leg]
    if not eligible:
        return []
    ordered = sorted(eligible, key=lambda c: (c["rank"], c["name"]))
    unique: list[dict] = []
    seen_sig: set[tuple] = set()
    # Keep heuristic winner first if present so Trial 1 can early-exit cleanly with zero overhead.
    winner_entry = next((c for c in ordered if c["name"] == winner_name), None)
    if winner_entry is not None:
        unique.append(winner_entry)
        seen_sig.add(_pose_signature(winner_entry["board"]))
    for c in ordered:
        sig = _pose_signature(c["board"])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        unique.append(c)
    if len(unique) <= k:
        return unique
    pool: list[dict] = [unique[0]]
    used_names = {unique[0]["name"]}
    seen_families = {_variant_family(unique[0]["name"])}
    # Fill with best representative of each distinct family first.
    for c in unique[1:]:
        if len(pool) >= k:
            break
        fam = _variant_family(c["name"])
        if fam not in seen_families:
            pool.append(c)
            used_names.add(c["name"])
            seen_families.add(fam)
    # Fill any remaining slots by heuristic rank.
    for c in unique[1:]:
        if len(pool) >= k:
            break
        if c["name"] not in used_names:
            pool.append(c)
            used_names.add(c["name"])
    return pool


def trial_is_clean_early_exit(trial: dict) -> bool:
    """Deterministic early exit when Trial 1 is already 100% routed, DRC-clean, interface-closed, and high-lint."""
    return (
        not trial.get("error")
        and not trial.get("sanitize_via_wipeout")
        and int(trial.get("isolation_breaches") or 0) == 0
        and int(trial.get("drc_router_caused") or 0) == 0
        and int(trial.get("drc_new_non_routing") or 0) == 0
        and int(trial.get("pairs_open") or 0) == 0
        and int(trial.get("domains_open_total") or 0) == 0
        and int(trial.get("lint_critical") or 0) == 0
        and int(trial.get("unrouted") or 0) == 0
        and float(trial.get("lint_raw_score") or 0.0) >= 75.0
    )


def trial_rank_key(trial: dict, heuristic_rank: tuple) -> tuple:
    """Compare trial-routed candidates: clean/zero-DRC -> closed diff-pairs & power domains -> zero critical lint -> coverage -> lint -> heuristic."""
    return (
        bool(trial.get("error")),
        bool(trial.get("sanitize_via_wipeout")),
        int(trial.get("isolation_breaches") or 0),
        int(trial.get("drc_router_caused") or 0),
        int(trial.get("drc_new_non_routing") or 0),
        int(trial.get("pairs_open") or 0),
        int(trial.get("domains_open_total") or 0),
        int(trial.get("lint_critical") or 0),
        -round(float(trial.get("coverage") or 0.0), 4),
        -round(float(trial.get("lint_raw_score") or 0.0), 2),
        heuristic_rank,
    )


def select_best_by_trial_route(
    src: str | Path,
    placed,
    info: dict,
    *,
    intent: dict,
    strategy: dict,
    out_root: str | Path,
    board_name: str,
    max_passes: int = 2,
    timeout_s: int = 300,
    trial_fn=None,
) -> tuple[object, dict, dict]:
    """Select the best placement from ``info['_trial_candidates']`` via fast deterministic 2-pass trial routing."""
    t0 = time.monotonic()
    pool = info.pop("_trial_candidates", None) or []
    heuristic_variant = (info.get("floorplan") or {}).get("selected_variant", "baseline")
    if len(pool) <= 1:
        report = {
            "status": "skipped",
            "reason": "k<=1" if len(pool) == 1 else "no_pool",
            "pool_size": len(pool),
            "heuristic_variant": heuristic_variant,
            "selected_variant": heuristic_variant,
            "changed": False,
            "trials": [],
            "seconds": 0.0,
        }
        info["trial_route_select"] = report
        return placed, info, report

    runner = trial_fn or route_chain_mod.trial_route_candidate
    root = Path(out_root)
    scored: list[tuple[tuple, dict, dict]] = []
    rows: list[dict] = []
    early_exited = False
    for idx, entry in enumerate(pool):
        name = entry["name"]
        trial = runner(
            src,
            entry["board"],
            intent=intent,
            strategy=strategy,
            out_root=root / f"t{idx}_{name}",
            board_name=board_name,
            max_passes=max_passes,
            timeout_s=timeout_s,
        )
        key = trial_rank_key(trial, entry["rank"])
        scored.append((key, entry, trial))
        rows.append({
            "slot": idx,
            "variant": name,
            "family": entry.get("family") or _variant_family(name),
            "coverage": trial.get("coverage"),
            "unrouted": trial.get("unrouted"),
            "drc_router_caused": trial.get("drc_router_caused"),
            "drc_new_non_routing": trial.get("drc_new_non_routing"),
            "sanitize_via_wipeout": trial.get("sanitize_via_wipeout"),
            "lint_raw_score": trial.get("lint_raw_score"),
            "lint_critical": trial.get("lint_critical"),
            "pairs_open": trial.get("pairs_open"),
            "domains_open_total": trial.get("domains_open_total"),
            "s6a_mode": trial.get("s6a_mode"),
            "router_passes": trial.get("router_passes"),
            "router_stop": trial.get("router_stop"),
            "deterministic": trial.get("deterministic"),
            "seconds": trial.get("seconds"),
            "error": trial.get("error"),
        })
        if idx == 0 and trial_is_clean_early_exit(trial):
            early_exited = True
            break

    _best_key, best_entry, _best_trial = min(scored, key=lambda item: item[0])
    chosen_variant = best_entry["name"]
    changed = chosen_variant != heuristic_variant
    best_board = best_entry["board"]
    best_info = best_entry["info"]
    best_info.pop("_trial_candidates", None)
    report = {
        "status": "early_exit_clean" if early_exited else "selected",
        "pool_size": len(pool),
        "evaluated": len(rows),
        "heuristic_variant": heuristic_variant,
        "selected_variant": chosen_variant,
        "changed": changed,
        "trials": rows,
        "seconds": round(time.monotonic() - t0, 2),
    }
    best_info["trial_route_select"] = report
    return best_board, best_info, report


def _refine_congestion(placed, info: dict, audit: dict, *, intent: dict | None, variant: str,
                       reservations_used: bool, seed: int, measure, t0: float,
                       sa_flags: dict | None = None, room_plan=None) -> tuple:
    """F5 guarded Cell Inflation loop (up to 3 rounds) driven by Rust PathFinder overflow or near-saturation."""
    cur_pf = congestion.estimate(placed)
    report: dict = {
        "available": bool(cur_pf.get("available")),
        "initial": congestion.public_summary(cur_pf),
        "rounds": [],
        "accepted_rounds": 0,
    }
    has_overflow = cur_pf.get("total_overflow", 0.0) > 1e-6
    near_sat = cur_pf.get("peak_utilization", 0.0) >= NEAR_SATURATION_UTIL
    if (not cur_pf.get("available") or (not has_overflow and not near_sat)
            or time.monotonic() - t0 >= INFLATION_TIME_GUARD_S):
        report["final"] = report["initial"]
        return placed, audit, report

    rigid_members = {r for group in (info.get("rigid_macros") or {}).get("members", []) for r in group}
    fixed_map = {**info["fixed"], **{r: "rigid macro member" for r in rigid_members}}
    fixed_set = set(fixed_map)
    dom_regions = domains.ref_regions(placed, set(info["fixed"]))
    cur_placed, cur_audit = placed, audit
    cur_metrics = _floorplan_metrics(cur_placed, intent) if intent else {"crossings": crossings(cur_placed)["count"]}

    for round_idx in range(MAX_INFLATION_ROUNDS):
        cur_overflow = cur_pf.get("total_overflow", 0.0) > 1e-6
        cur_near_sat = cur_pf.get("peak_utilization", 0.0) >= NEAR_SATURATION_UTIL
        if (not cur_overflow and not cur_near_sat) or time.monotonic() - t0 >= INFLATION_TIME_GUARD_S:
            break
        if cur_overflow:
            infl = congestion.part_inflations(cur_placed, cur_pf, fixed_set, scale_mm=0.2 * (round_idx + 1))
            mode_tag = "overflow"
        else:
            probe_pf = congestion.estimate(cur_placed, capacity_scale=NEAR_SATURATION_UTIL)
            infl = congestion.part_inflations(
                cur_placed, probe_pf, fixed_set, max_inflate_mm=0.25, scale_mm=0.12 * (round_idx + 1)
            )
            mode_tag = "near_saturation"
        if not infl:
            break
        inf_pb = problem.build(
            cur_placed, side_policy="expert", intent=intent,
            floorplan=(variant in ("blocks", "blocks_s2", "combined", "combined_s2", "rooms", "rooms_s2", "aprons")),
            reserve=reservations_used,
            inflations=infl, fixed_override=fixed_map, sa_flags=sa_flags, room_plan=room_plan,
        )
        inf_core = problem.rust_problem(inf_pb, w_cross=W_CROSS)
        start_poses = inf_pb.poses()
        inf_core.set_positions(start_poses)
        diag = problem.board_diag(inf_pb)
        prio = sorted((i for i, ref in enumerate(inf_pb.refs) if ref in infl),
                      key=lambda i: (-infl[inf_pb.refs[i]], i))
        failed = inf_core.legalize(LEGALIZE_STEP_MM, diag, prio)
        if failed:
            inf_core.set_positions(start_poses)
            failed = inf_core.legalize(LEGALIZE_STEP_MM / 2, diag, sorted(set(failed)))
        if failed:
            report["rounds"].append({"round": round_idx + 1, "inflated_parts": len(infl),
                                     "accepted": False, "reason": "legalize_failed"})
            break
        iters = min(60_000, max(20_000, 1000 * len(infl)))
        inf_core.anneal(iters, seed + 101 * (round_idx + 1), max(diag * 0.08, 0.8), 0.05)
        if inf_core.illegal_parts():
            report["rounds"].append({"round": round_idx + 1, "inflated_parts": len(infl),
                                     "accepted": False, "reason": "illegal_after_anneal"})
            continue
        cand = problem.apply(inf_pb, inf_core.positions())
        findings = legality.check(cand, fixed=set(info["fixed"]))
        th_findings = [f for f in findings if not f.fixed and f.detail.startswith("thru_hole_pads:")]
        if th_findings and "F" in inf_pb.sides.values() and "B" in inf_pb.sides.values():
            cand, inf_core, findings = _resolve_movable_th_collisions(
                cand, inf_pb, inf_pb, inf_core, list(range(len(inf_pb.parts))), {}, diag, th_findings, findings
            )
        cand, inf_core, findings = _resolve_edge_copper_clearances(
            cand, inf_pb, inf_pb, inf_core, list(range(len(inf_pb.parts))), {}, diag, findings
        )
        cand, inf_core, findings = _resolve_mask_aperture_collisions(
            cand, inf_pb, inf_pb, inf_core, list(range(len(inf_pb.parts))), {}, diag, findings
        )
        if any(not f.fixed for f in findings) or not domains.footprints_in_domains(cand.footprints, dom_regions):
            report["rounds"].append({"round": round_idx + 1, "inflated_parts": len(infl),
                                     "accepted": False, "reason": "legality"})
            continue
        cand_audit = measure(cand)
        if cand_audit["clear"] < cur_audit["clear"]:
            report["rounds"].append({"round": round_idx + 1, "inflated_parts": len(infl),
                                     "accepted": False, "reason": "blocked_escape"})
            continue
        if intent:
            cand_metrics = _floorplan_metrics(cand, intent)
            if ((cand_metrics["decap_median_mm"] or 0.0) > (cur_metrics["decap_median_mm"] or math.inf) + 1e-3
                    or (cand_metrics["all_decap_p90_mm"] or 0.0) > (cur_metrics["all_decap_p90_mm"] or math.inf) + 1e-3):
                min_clear = cur_audit["clear"]

                def _pres(bs, _mc=min_clear):
                    return measure(bs)["clear"] >= _mc

                cand, _ = decap.refine(cand, intent, fixed_set, preserve_escapes=_pres, room_plan=room_plan)
                cand_audit = measure(cand)
                if any(not f.fixed for f in legality.check(cand, fixed=set(info["fixed"]))) or (
                    cand_audit["clear"] < cur_audit["clear"]
                ):
                    report["rounds"].append({"round": round_idx + 1, "inflated_parts": len(infl),
                                             "accepted": False, "reason": "decap_legality"})
                    continue
        cand_pf = congestion.estimate(cand)
        cand_metrics = _floorplan_metrics(cand, intent) if intent else {"crossings": crossings(cand)["count"]}
        if cur_overflow:
            improved = (
                cand_pf["total_overflow"] < cur_pf["total_overflow"] - 1e-3
                or (cand_pf["total_overflow"] <= cur_pf["total_overflow"] + 1e-6
                    and cand_pf["routability_cost"] < cur_pf["routability_cost"] * 0.99)
            )
        else:
            improved = cand_pf["total_overflow"] <= 1e-6 and (
                cand_pf["peak_utilization"] < cur_pf["peak_utilization"] - 0.02
                or cand_pf["routability_cost"] < cur_pf["routability_cost"] * 0.99
            )
        big_relief = cur_pf["total_overflow"] > 1e-6 and cand_pf["total_overflow"] <= cur_pf["total_overflow"] * 0.75
        xing_tol = max(4, int(0.04 * cur_metrics["crossings"])) if big_relief else 0
        no_regress = cand_metrics["crossings"] <= cur_metrics["crossings"] + xing_tol
        if intent and no_regress:
            no_regress = (
                (cand_metrics["decap_median_mm"] or 0.0) <= (cur_metrics["decap_median_mm"] or math.inf) + 1e-3
                and (cand_metrics["all_decap_p90_mm"] or 0.0) <= (cur_metrics["all_decap_p90_mm"] or math.inf) + 1e-3
                and cand_metrics["resolved_decaps"] >= cur_metrics["resolved_decaps"]
            )
        entry = {
            "round": round_idx + 1,
            "mode": mode_tag,
            "inflated_parts": len(infl),
            "overflow_before": cur_pf["total_overflow"],
            "overflow_after": cand_pf["total_overflow"],
            "peak_util_before": cur_pf["peak_utilization"],
            "peak_util_after": cand_pf["peak_utilization"],
            "rcost_before": cur_pf["routability_cost"],
            "rcost_after": cand_pf["routability_cost"],
            "accepted": bool(improved and no_regress),
        }
        if improved and no_regress:
            cur_placed, cur_pf, cur_audit, cur_metrics = (
                cand, cand_pf, cand_audit, cand_metrics
            )
            report["accepted_rounds"] += 1
        else:
            entry["reason"] = "no_improvement" if not improved else "metric_regression"
        report["rounds"].append(entry)

    report["final"] = congestion.public_summary(cur_pf)
    return cur_placed, cur_audit, report


def _esd_max_connector_mm(board, intent: dict | None) -> float | None:
    from ..ir import is_ground_net, is_power_net

    parts = (intent or {}).get("parts") or {}
    by_ref = {fp.ref: fp for fp in board.footprints}
    worst: float | None = None
    for ref, meta in parts.items():
        rc = meta.get("role")
        tc = meta.get("target")
        if not rc or model.is_uncertain(rc) or rc.get("value") != "esd" or not tc or model.is_uncertain(tc):
            continue
        conn_ref = (tc.get("value") or {}).get("ref")
        if ref not in by_ref or not conn_ref or conn_ref not in by_ref:
            continue
        esd_fp, conn_fp = by_ref[ref], by_ref[conn_ref]
        shared = sorted(esd_fp.nets & conn_fp.nets)
        sig_nets = [n for n in shared if not is_ground_net(n) and not is_power_net(n)]
        check_nets = sig_nets or [n for n in shared if not is_ground_net(n)] or shared
        for net in check_nets:
            sp = [pt for p, pt in esd_fp.pads_world() if p.net == net]
            cp = [pt for p, pt in conn_fp.pads_world() if p.net == net]
            if sp and cp:
                d = min(math.hypot(a[0] - b[0], a[1] - b[1]) for a in sp for b in cp)
                worst = d if worst is None else max(worst, d)
    return round(worst, 3) if worst is not None else None


def _sensitive_net_hpwl_mm(board, intent: dict) -> float | None:
    """Total HPWL (mm) across SENSITIVE_ANALOG, POWER_HIGH_CURRENT, and SW_NODE nets."""
    sens_nets: set[str] = set()
    for net_name, meta in ((intent or {}).get("nets") or {}).items():
        if not isinstance(meta, dict):
            continue
        cls_claim = meta.get("class")
        if cls_claim and not model.is_uncertain(cls_claim):
            cval = str(cls_claim.get("value") or "").upper()
            if cval in ("SENSITIVE_ANALOG", "POWER_HIGH_CURRENT", "SW_NODE"):
                sens_nets.add(net_name)
    if not sens_nets:
        return None
    pts_by_net: dict[str, list[tuple[float, float]]] = {}
    for fp in board.footprints:
        for pad, pt in fp.pads_world():
            if pad.net in sens_nets:
                pts_by_net.setdefault(pad.net, []).append(pt)
    total = 0.0
    counted = 0
    for pts in pts_by_net.values():
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
        counted += 1
    return round(total, 2) if counted > 0 else None


def _pin_affinity_max_mm(board, intent: dict) -> float | None:
    """Maximum world-pad distance (mm) across active pin_affinities constraints."""
    p_affs = (intent or {}).get("pin_affinities") or ()
    if not p_affs:
        return None
    by_ref = {fp.ref: fp for fp in board.footprints}
    pad_cache: dict[str, dict[str, tuple[float, float]]] = {}

    def _pad_xy(spec: str) -> tuple[float, float] | None:
        if "." not in spec:
            return None
        ref, pin = spec.split(".", 1)
        fp = by_ref.get(ref)
        if fp is None:
            return None
        pmap = pad_cache.get(ref)
        if pmap is None:
            pmap = pad_cache[ref] = {str(p.number): pt for p, pt in fp.pads_world()}
        return pmap.get(pin)

    worst: float | None = None
    for pac in p_affs:
        if model.is_uncertain(pac):
            continue
        pv = pac.get("value") or {}
        pa = _pad_xy(str(pv.get("pin_a") or ""))
        pb = _pad_xy(str(pv.get("pin_b") or ""))
        if pa is not None and pb is not None:
            d = math.hypot(pa[0] - pb[0], pa[1] - pb[1])
            worst = d if worst is None else max(worst, d)
    return round(worst, 3) if worst is not None else None


def _floorplan_metrics(board, intent: dict) -> dict:
    loops = critical_loops_intent(board, intent)
    distance = loops["resolved_decap_pin_distance"]
    xtal_ic = loops.get("crystal_ic_distance") or {}
    xtal_ld = loops.get("crystal_load_distance") or {}
    xings = crossings(board)
    reg = regularity(board)
    rudy_m = rudy(board)
    pf_m = congestion.estimate(board)
    hpwl_sig = float(hpwl(board).get("signal_mm") or 0.0)
    reg_score = (
        100.0 * (
            0.40 * reg["aligned_fraction"]
            + 0.25 * reg["rotation_on_90_grid"]
            + 0.15 * reg["dominant_axis_fraction"]
            + 0.20 * reg.get("spacing_uniformity", 1.0)
        )
        if reg.get("n") else None
    )
    ratsnest_score = 100.0 / (1.0 + 4.0 * xings["per_edge"])
    d_all = loops["decap_pin_distance"]
    decap_score = None
    if d_all.get("n"):
        med_s = max(0.0, min(100.0, 100.0 * (DECAP_BAD_MM - d_all["median_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM)))
        p90_v = d_all.get("p90_mm", d_all["median_mm"])
        p90_s = max(0.0, min(100.0, 100.0 * (DECAP_BAD_MM - p90_v) / (DECAP_BAD_MM - DECAP_GOOD_MM)))
        decap_score = 0.65 * med_s + 0.35 * p90_s
    xtal_terms: list[float] = []
    if xtal_ic.get("n"):
        xtal_terms.append(max(0.0, min(100.0, 100.0 * (DECAP_BAD_MM - xtal_ic["max_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM))))
    if xtal_ld.get("n"):
        xtal_terms.append(max(0.0, min(100.0, 100.0 * (DECAP_BAD_MM - xtal_ld["max_mm"]) / (DECAP_BAD_MM - DECAP_GOOD_MM))))
    xtal_score = (sum(xtal_terms) / len(xtal_terms)) if xtal_terms else None
    if decap_score is not None and xtal_score is not None:
        loop_score = 0.70 * decap_score + 0.30 * xtal_score
    elif decap_score is not None:
        loop_score = decap_score
    else:
        loop_score = xtal_score
    rout_score = (100.0 * (1.0 - rudy_m["over_capacity_fraction"])) if rudy_m.get("available") else None
    weighted_terms = [
        (rout_score, 35.0),
        (loop_score, 25.0),
        (ratsnest_score, 15.0),
        (reg_score, 15.0),
    ]
    w_sum = sum(w for v, w in weighted_terms if v is not None)
    pro_est = round(sum(v * w for v, w in weighted_terms if v is not None) / w_sum, 2) if w_sum > 0 else 0.0
    from ..eval import rf_and_escape
    from ..eval.senior_scorecard import audit_blocked_ic_fronts, audit_pad_polarity

    pol = audit_pad_polarity(board, intent)
    fr = audit_blocked_ic_fronts(board)
    vg = rf_and_escape.audit_via_gap_exact(board, intent)
    return {
        "crossings": xings["count"],
        "decap_p90_mm": distance.get("p90_mm"),
        "resolved_decaps": distance["n"],
        "all_decap_p90_mm": d_all.get("p90_mm"),
        "decap_max_mm": d_all.get("max_mm"),
        "decap_median_mm": d_all.get("median_mm"),
        "crystal_ic_max_mm": xtal_ic.get("max_mm"),
        "crystal_ic_median_mm": xtal_ic.get("median_mm"),
        "crystal_load_max_mm": xtal_ld.get("max_mm"),
        "sensitive_hpwl_mm": _sensitive_net_hpwl_mm(board, intent),
        "pin_affinity_max_mm": _pin_affinity_max_mm(board, intent),
        "regularity_score": round(reg_score, 2) if reg_score is not None else None,
        "placement_pro_score": pro_est,
        "esd_max_mm": _esd_max_connector_mm(board, intent),
        "pad_polarity_backwards": pol["backwards_count"],
        "ic_fronts_blocked": fr["blocked_count"],
        "via_gap_failed": vg["failed"],
        "hpwl_mm": round(hpwl_sig, 2),
        "pf_overflow": round(float(pf_m.get("total_overflow") or 0.0), 3),
        "pf_unrouted": int(pf_m.get("unrouted_connections") or 0),
        "pf_rcost": round(float(pf_m.get("routability_cost") or 0.0), 2),
    }


def _electrical_excess_mm(metrics: dict) -> float:
    """Total electrical-integrity excess (mm) beyond declared decap/crystal thresholds."""
    med = metrics.get("decap_median_mm")
    all_p90 = metrics.get("all_decap_p90_mm")
    xtal_max = metrics.get("crystal_ic_max_mm")
    xtal_ld_max = metrics.get("crystal_load_max_mm")
    decap_med_excess = max(0.0, (med or 0.0) - 3.5)
    decap_p90_excess = max(0.0, (all_p90 or 0.0) - DECAP_BAD_MM)
    xtal_excess = (
        max(0.0, (xtal_max or 0.0) - DECAP_BAD_MM)
        + max(0.0, (xtal_ld_max or 0.0) - DECAP_BAD_MM)
    )
    return decap_med_excess + 0.75 * decap_p90_excess + xtal_excess


def _floorplan_rank(info: dict, metrics: dict, audit: dict, *, baseline_metrics: dict | None = None) -> tuple:
    tail = metrics["decap_p90_mm"]
    all_p90 = metrics.get("all_decap_p90_mm")
    xtal_max = metrics.get("crystal_ic_max_mm")
    sens_hpwl = metrics.get("sensitive_hpwl_mm")
    # Electrical integrity gate anchored to existing DECAP_BAD_MM (6.0 mm):
    # prevents a candidate with blown-out decap p90 or crystal loop from winning on cosmetic/geometric gains.
    electrical_bucket = round(_electrical_excess_mm(metrics), 1)
    esd_pen = 1 if (metrics.get("esd_max_mm") or 0.0) > 10.0 else 0
    pf_unrouted = int(metrics.get("pf_unrouted") or 0)
    pro = float(metrics.get("placement_pro_score") or 0.0)
    # Precision, escape, electrical-relative, and Rust PathFinder global routability adjustment.
    pol_b = int(metrics.get("pad_polarity_backwards") or 0)
    fr_b = int(metrics.get("ic_fronts_blocked") or 0)
    vg_f = int(metrics.get("via_gap_failed") or 0)
    pf_ov = float(metrics.get("pf_overflow") or 0.0)
    pf_rc = float(metrics.get("pf_rcost") or 0.0)
    hp_mm = float(metrics.get("hpwl_mm") or 0.0)
    tot_exits = int(audit.get("total") or 0)
    clr_exits = int(audit.get("clear") or 0)
    blk_exit_rate = max(0, tot_exits - clr_exits) / tot_exits if tot_exits > 0 else 0.0
    rel_bonus = 0.0
    if baseline_metrics is not None:
        base_rc = float(baseline_metrics.get("pf_rcost") or 0.0)
        base_hp = float(baseline_metrics.get("hpwl_mm") or 0.0)
        base_sens = baseline_metrics.get("sensitive_hpwl_mm")
        base_xtal = baseline_metrics.get("crystal_ic_max_mm")
        base_p90 = baseline_metrics.get("all_decap_p90_mm")
        if base_rc > 10.0 and pf_rc > 0.0:
            rel_bonus += max(-12.0, min(14.0, 45.0 * (base_rc - pf_rc) / base_rc))
        if base_hp > 30.0 and hp_mm > 0.0:
            rel_bonus += max(-8.0, min(10.0, 35.0 * (base_hp - hp_mm) / base_hp))
        if base_sens is not None and sens_hpwl is not None and base_sens > 5.0 and sens_hpwl > 0.0:
            rel_bonus += max(-10.0, min(12.0, 30.0 * (base_sens - sens_hpwl) / base_sens))
        if base_xtal is not None and xtal_max is not None and base_xtal > 1.0 and xtal_max > 0.0:
            rel_bonus += max(-8.0, min(8.0, 20.0 * (base_xtal - xtal_max) / base_xtal))
        if base_p90 is not None and all_p90 is not None and base_p90 > 1.5 and all_p90 > 0.0:
            rel_bonus += max(-8.0, min(8.0, 20.0 * (base_p90 - all_p90) / base_p90))
    adj_pro = (
        pro
        + rel_bonus
        - min(10.0, 3.0 * pf_ov)
        - min(4.0, 0.35 * pol_b)
        - min(6.0, 0.20 * fr_b)
        - min(5.0, 0.75 * vg_f)
        - min(12.0, 12.0 * blk_exit_rate)
    )
    # Primary ranker: legality -> ESD safety -> hard keepout routability (pf_unrouted)
    # -> electrical integrity bucket (decap + crystal) -> PathFinder+electrical+escape-adjusted Pro Score
    # -> clear exits -> crossings -> decap p90 tail.
    return (
        *_legality_key(info),
        esd_pen,
        pf_unrouted,
        electrical_bucket,
        -round(adj_pro, 2),
        -clr_exits,
        metrics["crossings"],
        tail if tail is not None else math.inf,
    )


def _compare_floorplans(
    candidate,
    candidate_info,
    baseline,
    baseline_info,
    intent: dict,
    *,
    base_metrics=None,
    candidate_audit: dict | None = None,
    baseline_audit: dict | None = None,
) -> dict:
    """Prefer the baseline when an equally legal trial worsens measured objectives without a Routability/Pro/Escape gain."""
    trial = _floorplan_metrics(candidate, intent)
    base = base_metrics if base_metrics is not None else _floorplan_metrics(baseline, intent)
    big_xing_win = (
        base.get("crossings") is not None
        and trial.get("crossings") is not None
        and base["crossings"] > 0
        and trial["crossings"] <= int(base["crossings"] * 0.95)
    )
    big_decap_win = (
        base.get("all_decap_p90_mm") is not None
        and trial.get("all_decap_p90_mm") is not None
        and (
            (
                base.get("decap_median_mm") is not None
                and trial.get("decap_median_mm") is not None
                and base["decap_median_mm"] - trial["decap_median_mm"] >= 1.5
                and trial["all_decap_p90_mm"] <= base["all_decap_p90_mm"] - 1.5
            )
            or (
                base["all_decap_p90_mm"] - trial["all_decap_p90_mm"] >= 1.5
                and (trial.get("decap_median_mm") or 0.0) <= (base.get("decap_median_mm") or 0.0) + 0.35
            )
        )
    )
    xtal_win = (
        base.get("crystal_ic_max_mm") is not None
        and trial.get("crystal_ic_max_mm") is not None
        and base["crystal_ic_max_mm"] - trial["crystal_ic_max_mm"] >= 1.5
    )
    sens_win = (
        base.get("sensitive_hpwl_mm") is not None
        and trial.get("sensitive_hpwl_mm") is not None
        and base["sensitive_hpwl_mm"] > 10.0
        and trial["sensitive_hpwl_mm"] <= 0.85 * base["sensitive_hpwl_mm"]
    )
    pro_win = (
        float(trial.get("placement_pro_score") or 0.0) >= float(base.get("placement_pro_score") or 0.0) + 1.0
        and (trial.get("decap_median_mm") or 0.0) <= max((base.get("decap_median_mm") or 0.0) + 0.25, 2.2)
        and (trial.get("all_decap_p90_mm") or 0.0) <= max((base.get("all_decap_p90_mm") or 0.0) + 1.2, 3.6)
    )
    base_ov = float(base.get("pf_overflow") or 0.0)
    trial_ov = float(trial.get("pf_overflow") or 0.0)
    base_rc = float(base.get("pf_rcost") or 0.0)
    trial_rc = float(trial.get("pf_rcost") or 0.0)
    base_hp = float(base.get("hpwl_mm") or 0.0)
    trial_hp = float(trial.get("hpwl_mm") or 0.0)
    base_eb = _electrical_excess_mm(base)
    trial_eb = _electrical_excess_mm(trial)
    electrical_cure = (
        (base_eb - trial_eb) >= 1.5
        and (base_rc <= 10.0 or trial_rc <= base_rc * 1.25)
    )
    rc_bloated = (
        base_rc > 10.0
        and trial_rc > base_rc * (1.25 if electrical_cure else 1.08)
        and not (base_ov >= 0.4 and trial_ov <= 0.55 * base_ov)
    )
    big_electrical_win = (
        (electrical_cure or xtal_win or sens_win)
        and not rc_bloated
        and (trial.get("all_decap_p90_mm") or 0.0) <= max((base.get("all_decap_p90_mm") or 0.0) + 0.75, DECAP_BAD_MM)
    )
    pf_ov_cut = base_ov >= 0.4 and trial_ov <= 0.55 * base_ov
    pf_rc_win = base_rc > 10.0 and trial_rc > 0.0 and trial_rc <= 0.94 * base_rc
    hpwl_rc_win = (
        base_hp > 50.0 and trial_hp > 0.0 and trial_hp <= 0.93 * base_hp
        and (base_rc <= 10.0 or trial_rc <= 0.99 * base_rc)
    )
    routability_win = (
        (pf_ov_cut or pf_rc_win or hpwl_rc_win)
        and not rc_bloated
        and (trial.get("decap_median_mm") or 0.0) <= max((base.get("decap_median_mm") or 0.0) + 0.85, 3.35)
        and (trial.get("all_decap_p90_mm") or 0.0) <= max((base.get("all_decap_p90_mm") or 0.0) + 1.5, 4.9)
    )
    base_clr = int((baseline_audit or {}).get("clear") or 0)
    cand_clr = int((candidate_audit or {}).get("clear") or 0)
    tot_ex = int((candidate_audit or {}).get("total") or (baseline_audit or {}).get("total") or 0)
    base_fr = int(base.get("ic_fronts_blocked") or 0)
    cand_fr = int(trial.get("ic_fronts_blocked") or 0)
    exit_jump = tot_ex > 0 and (cand_clr - base_clr) >= max(4, int(0.25 * tot_ex))
    front_cut = base_fr >= 4 and (base_fr - cand_fr) >= max(4, int(0.50 * base_fr))
    big_escape_win = (
        (exit_jump or front_cut)
        and not rc_bloated
        and (trial.get("decap_median_mm") or 0.0) <= max((base.get("decap_median_mm") or 0.0) + 0.35, 2.5)
        and (trial.get("all_decap_p90_mm") or 0.0) <= max((base.get("all_decap_p90_mm") or 0.0) + 1.2, 3.6)
    )
    p90_tol = (
        1.6 if routability_win
        else (1.2 if (pro_win or big_escape_win)
              else (0.75 if (electrical_cure and (trial.get("all_decap_p90_mm") or 0.0) <= DECAP_BAD_MM)
                    else (0.15 if big_xing_win else 0.0)))
    )
    xing_tol = (
        max(10, int((base.get("crossings") or 0) * 0.35))
        if (electrical_cure and base.get("crossings"))
        else (
            max(6, int((base.get("crossings") or 0) * 0.25))
            if (routability_win or ((big_decap_win or big_electrical_win) and base.get("crossings")))
            else (max(2, int((base.get("crossings") or 0) * 0.15)) if big_escape_win else (2 if pro_win else 0))
        )
    )
    regressions = []
    for key in ("crossings", "decap_p90_mm", "all_decap_p90_mm"):
        bval = base.get(key)
        tval = trial.get(key)
        if bval is None:
            continue
        tol = xing_tol if key == "crossings" else p90_tol
        if tval is None or tval > bval + tol:
            regressions.append(key)
    b_xtal = base.get("crystal_ic_max_mm")
    t_xtal = trial.get("crystal_ic_max_mm")
    if b_xtal is not None and (t_xtal is None or t_xtal > max(b_xtal + 1.0, DECAP_BAD_MM)):
        regressions.append("crystal_ic_max_mm")
    if trial["resolved_decaps"] < base["resolved_decaps"]:
        regressions.append("resolved_decap_coverage")
    if rc_bloated:
        regressions.append("pathfinder_congestion")
    trial_key, base_key = _legality_key(candidate_info), _legality_key(baseline_info)
    return {"candidate": trial, "baseline": base, "regressions": regressions,
            "use_baseline": base_key < trial_key or (base_key == trial_key and bool(regressions))}


def _greedy_start(pb: problem.PlaceProblem) -> list[tuple[float, float, int]]:
    xs = [p[0] for ring in pb.outers for p in ring]
    ys = [p[1] for ring in pb.outers for p in ring]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    golden = math.pi * (3 - math.sqrt(5))
    out = []
    for n, part in enumerate(pb.parts):
        if part[5]:
            out.append((part[7], part[8], part[9]))
        else:
            rad = 0.4 * math.sqrt(n + 1)
            out.append((cx + rad * math.cos(n * golden), cy + rad * math.sin(n * golden), 0))
    return out


def place_board(board_path: str | Path, *, out_dir: str | Path | None = None, side_policy: str | None = None,
                mode: str = "best", seed: int = 0, route: bool = True,
                router_timeout_s: int | None = None, intent_path: str | Path | None = None,
                floorplan: bool = False, schematic_path: str | Path | None = None,
                cluster_refs: list[str] | None = None, s6a: bool = True,
                preserve_routing: str = "none", silkscreen_policy: str = "assembly_only",
                fab_profile: str = "ipc_standard", keep_placement: bool = False,
                restarts: int | None = None, monotonic: bool = False,
                strategy: dict | None = None) -> dict:
    """Inputs that decide the output (P7): the board, the intent (file or netlist draft), the seed, the config."""
    from .. import silkscreen as silk_mod
    from ..intent.resolve import resolve
    from ..intent.resolve import side_policy as policy_of

    eff_strategy = normalize_strategy(strategy)
    if strategy and "placement_mode" in strategy:
        mode = eff_strategy["placement_mode"]
    if restarts is None and eff_strategy["restarts"] is not None:
        restarts = eff_strategy["restarts"]

    if preserve_routing not in ("none", "outside_cluster"):
        raise ValueError(f"unsupported preserve_routing mode: {preserve_routing!r}")
    if preserve_routing == "outside_cluster" and cluster_refs is None:
        raise ValueError("preserve_routing='outside_cluster' is only valid with cluster_refs")
    if keep_placement and (cluster_refs is not None or schematic_path is not None):
        raise ValueError("keep_placement=True cannot be combined with cluster_refs or schematic_path")
    if silkscreen_policy not in silk_mod.SILKSCREEN_POLICIES:
        raise ValueError(f"unsupported silkscreen_policy: {silkscreen_policy!r}")
    if fab_profile not in silk_mod.FAB_PROFILES:
        raise ValueError(f"unsupported fab_profile: {fab_profile!r}")
    src = Path(board_path).resolve()
    reference = read_board(src)
    source_identity = quality.identity(src) if reference.source.get("eda") == "kicad" else None
    board, cold = reference, None
    if cluster_refs is not None and schematic_path is not None:
        raise ValueError("cluster placement requires the existing layout (no schematic_path)")
    if cluster_refs is not None and route and preserve_routing != "outside_cluster":
        raise ValueError("cluster placement requires route=False unless preserve_routing='outside_cluster'")
    if schematic_path is not None:
        from ..io.schematic_input import cold_input

        declared = resolve(reference, intent_path)[0] if intent_path else None
        board, cold = cold_input(reference, Path(schematic_path).resolve(strict=True), intent=declared)
    intent, intent_info = resolve(board, intent_path)
    side_policy = policy_of(intent, side_policy)
    if cluster_refs is not None:
        if any(ref not in cluster_refs and claim["value"]["mode"] == "region"
               for ref, claim in intent.get("mechanical", {}).items()):
            raise ValueError("cluster intent cannot relocate an outside footprint")
        board, cluster_meta = _cluster_input(reference, cluster_refs, intent)
        # Cluster placement is a local ECO; all components stay on their current side.
        side_policy = "expert"
    else:
        cluster_meta = None
    outline_info = None
    if eff_strategy["auto_size_outline"]:
        if cluster_refs is not None or keep_placement or schematic_path is not None:
            raise ValueError("strategy.auto_size_outline needs a full placement of the existing layout "
                             "(not cluster_refs, keep_placement or schematic_path)")
        board, outline_info = sizing_mod.auto_size_outline(board, intent, fixed=problem.fixed_parts(board, intent))
    outside = set(board.placement_anchors) if cluster_refs is not None else set()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = (Path(out_dir) if out_dir else RUNTIME_DIR / "place" / f"{board.name}-{stamp}").resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    if keep_placement:
        placed = board.copy()
        fixed_map = problem.fixed_parts(placed, intent)
        boxes = {fp.ref: problem.local_box(fp) for fp in placed.footprints}
        info = {
            "mode": "keep_placement",
            "fixed": fixed_map,
            "movable": 0,
            "seconds_s0_s5": 0.0,
            "strict_violations": sum(not f.fixed for f in legality.check(placed, fixed=set(fixed_map))),
            "illegal_after_s5": [],
            "s4_failed": [],
            "mechanical_anchors": [],
            "floorplan": {
                "selected_variant": "keep_placement",
                "quality_guard": None,
                "reservations_used": False,
                "reserved_pad_count": 0,
                "escape": escape.audit(placed, escape.envelopes(placed, intent, boxes)),
            },
        }
    else:
        solve_kwargs: dict = {
            "side_policy": side_policy, "mode": mode, "seed": seed, "intent": intent,
            "floorplan": floorplan,
        }
        if restarts is not None:
            solve_kwargs["restarts"] = restarts
        if eff_strategy["regularity_weight"] is not None:
            solve_kwargs["w_reg"] = eff_strategy["regularity_weight"]
        if eff_strategy["crossing_weight"] is not None:
            solve_kwargs["w_cross_override"] = eff_strategy["crossing_weight"]
        if not eff_strategy["soft_overlap_phase"]:
            solve_kwargs["soft_overlap_phase"] = False
        if eff_strategy["floorplan_rooms"] != "auto":
            solve_kwargs["floorplan_rooms"] = eff_strategy["floorplan_rooms"]
        use_trial_select = (
            eff_strategy["trial_route_select"] == "auto"
            and route
            and floorplan
            and cold is None
            and cluster_refs is None
            and bool(intent)
        )
        if use_trial_select:
            solve_kwargs["return_trial_pool"] = True
        placed, info = solve(board, **solve_kwargs)
        if use_trial_select:
            placed, info, _trial_rep = select_best_by_trial_route(
                src,
                placed,
                info,
                intent=intent,
                strategy=eff_strategy,
                out_root=run_dir / "trial_select",
                board_name=board.name,
            )
        else:
            info.pop("_trial_candidates", None)
        if monotonic and cold is None and cluster_refs is None and intent:
            ref_fixed = set(info["fixed"])
            ref_viols = sum(not f.fixed for f in legality.check(board, fixed=ref_fixed))
            if ref_viols == 0 and info["strict_violations"] == 0:
                ref_m = _floorplan_metrics(board, intent)
                cand_m = _floorplan_metrics(placed, intent)
                if float(ref_m["placement_pro_score"]) > float(cand_m["placement_pro_score"]) + 0.5:
                    placed = board.copy()
                    info["floorplan"]["selected_variant"] = "monotonic_reference"
                    info["monotonic_guard"] = {
                        "kept_reference": True,
                        "reference_pro_score": ref_m["placement_pro_score"],
                        "candidate_pro_score": cand_m["placement_pro_score"],
                    }
                else:
                    info["monotonic_guard"] = {
                        "kept_reference": False,
                        "reference_pro_score": ref_m["placement_pro_score"],
                        "candidate_pro_score": cand_m["placement_pro_score"],
                    }
        if eff_strategy["interface_fit"] == "auto" and route and cold is None and cluster_refs is None and intent:
            from . import interface_fit as fit_mod

            fit_trial = fit_mod.make_route_trial(src, intent, eff_strategy, run_dir / "interface_fit",
                                                 silkscreen_policy=silkscreen_policy, fab_profile=fab_profile)
            placed, info, fit_report = fit_mod.improve(placed, info, intent=intent,
                                                       resolve=lambda b: solve(b, **solve_kwargs),
                                                       route_trial=fit_trial, fixed=set(info["fixed"]))
            fit_report.pop("_accepted_trial", None)
            info["interface_fit"] = fit_report
        if eff_strategy["route_repair"] == "auto" and route and cold is None and cluster_refs is None and intent:
            from . import interface_fit as fit_mod
            from . import route_repair as repair_mod

            repair_trial = fit_mod.make_route_trial(src, intent, eff_strategy, run_dir / "route_repair",
                                                    silkscreen_policy=silkscreen_policy, fab_profile=fab_profile)
            placed, info, repair_report = repair_mod.repair(placed, info, intent=intent,
                                                            resolve=lambda b: solve(b, **solve_kwargs),
                                                            route_trial=repair_trial, fixed=set(info["fixed"]))
            info["route_repair"] = repair_report
    if cluster_refs is not None:
        relocates = any(row["mode"] == "region" for row in info["mechanical_anchors"])
        if info["movable"] == 0 and not relocates:
            raise ValueError("cluster has no movable footprint")
        original_violations = sum(not finding.fixed for finding in legality.check(board, fixed=outside))
        before = {"strict_violations": original_violations, "illegal_after_s5": [], "s4_failed": []}
        guard = _compare_floorplans(placed, info, board, before, intent)
        # Explicit relocation constraints must still be honored even if the original scores better.
        kept_original = guard["use_baseline"] and not relocates
        if kept_original:
            placed = board
            info.update(before, cost_final_stage="rejected_cluster_candidate")
            info["floorplan"].update(selected_variant="original", quality_guard=None, reservations_used=False,
                                     reserved_pad_count=0, escape=escape.audit(
                                         board, escape.envelopes(board, intent,
                                                                  {fp.ref: problem.local_box(fp) for fp in board.footprints})))
            info.pop("rigid_macros", None)
        for fp in placed.footprints:
            fp.locked = reference.fp(fp.ref).locked
        for ref in outside:
            info["fixed"].setdefault(ref, board.placement_anchors[ref])
        if any(
            (fp.position, fp.rotation, fp.side) != (reference.fp(fp.ref).position, reference.fp(fp.ref).rotation,
                                                    reference.fp(fp.ref).side)
            for fp in placed.footprints if fp.ref in outside
        ):
            raise RuntimeError("cluster placement moved an anchored footprint")
        info["cluster_guard"] = {**guard, "kept_original": kept_original}
        info["cluster"] = {**cluster_meta, **guard, "kept_original": kept_original}
        info["zones_require_refill"] = cluster_meta["zones_require_refill"]
    if cold is not None:
        for ref, reason in cold["anchors"].items():
            placed.fp(ref).locked = reference.fp(ref).locked
            info["fixed"][ref] = reason
        cold["assembly_sides"] = side_policy
        if info["movable"] == 0 and cold["reset_poses"]:
            raise RuntimeError("cold placement did not expose any reset footprints to the solver")
        info["cold_input"] = cold
    write_stats: dict = {}
    eco_preserve = cluster_refs is not None and preserve_routing == "outside_cluster"
    from ..route import dru as dru_mod

    dru_rules = dru_mod.extract_effective_rules(src.with_suffix(".kicad_dru"))
    silk_cfg = silk_mod.build_config(
        placed, intent, policy=silkscreen_policy, fab_profile=fab_profile, dru_rules=dru_rules,
    )
    def write_trial(candidate, target):
        stats: dict = {}
        path = route_chain_mod.write_placed(src, candidate, target, intent=intent, silkscreen_policy=silkscreen_policy,
                                            fab_profile=fab_profile, dru_rules=dru_rules, eco_preserve=eco_preserve,
                                            cold=cold is not None, keep_placement=keep_placement, result_out=stats)
        return path, stats

    out_board, write_stats = write_trial(placed, run_dir / f"{board.name}.placed.kicad_pcb")
    reviewer = placement_review = None
    time_gate_s = max(300, int(1.5 * int(info.get("movable") or 0)))
    if outline_info is not None:
        info["auto_size_outline"] = outline_info
    if reference.source.get("eda") == "kicad":
        reviewer = quality.PlacementReview(reference, intent, info["fixed"], info["mechanical_anchors"],
                                           cold=cold is not None, fab_profile=fab_profile)
        if outline_info and outline_info.get("applied"):
            # auto_size_outline moved these edge parts with their edge on purpose: hold them there.
            for ref in outline_info["moved_with_edge"]:
                if ref in reviewer.expected:
                    reviewer.expected[ref] = board.fp(ref)
        out_board, placed, placement_review = review.run(
            out_board, reviewer, run_dir / "review", write_trial, allow_reference=False,
        )
        write_stats = placement_review.pop("write_stats", write_stats)
        if len(placement_review["rounds"]) > 1:
            silk_cfg = silk_mod.build_config(placed, intent, policy=silkscreen_policy,
                                              fab_profile=fab_profile, dru_rules=dru_rules)
            boxes = {fp.ref: problem.local_box(fp) for fp in placed.footprints}
            info["floorplan"]["escape"] = escape.audit(placed, escape.envelopes(placed, intent, boxes))
            repairs = [row["action"] for row in placement_review["rounds"][1:] if row["accepted"]]
            if repairs:
                info["cost_final_stage"] = repairs[-1]
        info["zones_require_refill"] = placement_review["zones_require_refill"]
        if info["seconds_s0_s5"] > time_gate_s and placement_review["status"] == "approved":
            placement_review["status"] = "failed"
            placement_review["reasons"] = ["placement_time_budget"]
    silk_raw = write_stats.get("silkscreen")
    if isinstance(silk_raw, dict):
        post_texts = silk_raw.pop("post_texts", [])
        silk_audit = silk_mod.audit_texts(
            post_texts, fab_profile=fab_profile, rules=placed.rules, board=placed, dru_rules=dru_rules,
        )
        info["silkscreen"] = {
            **silk_raw,
            "density": silk_cfg["density"],
            "audit": silk_audit,
        }
    else:
        info["silkscreen"] = {"policy": silkscreen_policy, "skipped": True}
    if eco_preserve:
        info["preserve_routing"] = {
            "mode": preserve_routing,
            "preserved_items": write_stats.get("preserved_routing"),
            "removed_items": write_stats.get("removed_routing"),
            "moved_footprints": write_stats.get("moved_footprints"),
            "unfilled_zones": write_stats.get("unfilled_zones"),
        }
    def run_route_trial(artifact, layout, cfg, root):
        # The same chain the benchmarks run (route_chain): S6b -> S6a -> route_check -> legend.
        chain = route_chain_mod.route_chain(
            artifact, src=src, intent=intent, strategy=eff_strategy, out_root=root, board_name=board.name,
            router_timeout_s=router_timeout_s, s6a=s6a, eco_preserve=eco_preserve,
            legend=({"cfg": cfg, "layout": layout, "fab_profile": fab_profile, "dru_rules": dru_rules}
                    if silkscreen_policy != "off" else None),
            legend_in_route=reviewer is not None, include_fill=reviewer is not None,
        )
        s6b_state.update(chain["s6b_state"])
        info["route_chain"] = {"stages": chain["stages"], "settings": chain["settings"]}
        return chain["result"], chain["saved"], chain["s6a_summary"], chain["silk"], chain["error"]

    s6b_state: dict = {}
    routed = routed_board = s6a_summary = route_problem = None
    route_root = run_dir
    placement_blocks_routing = route and placement_review is not None and placement_review["status"] != "approved"
    if route and not placement_blocks_routing:
        routed, routed_board, s6a_summary, routed_silk, route_problem = run_route_trial(out_board, placed, silk_cfg, route_root)
        if routed_silk:
            info["silkscreen"] = routed_silk
    fixed = set(info["fixed"])
    evaluation = evaluate(
        placed,
        routed["metrics"] if routed else None,
        fixed,
        intent,
        copper_board=routed_board,
        route_drc=(routed.get("stages", {}).get("drc") if routed else None),
    )
    reference_for_score = reference
    if cold is not None or cluster_refs is not None:
        reference_for_score = board.copy()
        for fp in reference_for_score.footprints:
            source = reference.fp(fp.ref)
            fp.x, fp.y, fp.rotation, fp.side, fp.locked = (
                source.x, source.y, source.rotation, source.side, source.locked
            )
    reference_evaluation = evaluate(reference_for_score, fixed=fixed, intent=intent)
    if placement_blocks_routing:
        routing_review = {"status": "blocked", "reasons": ["placement_not_approved"]}
    else:
        routing_review = {"status": "failed" if route_problem else "not_requested",
                          "reasons": [route_problem] if route_problem else []}
    if routed and reviewer and routed_board is not None:
        path = Path(routed["artifacts"]["routed_board"])
        routing_review = review.routed_evidence(path, routed_board, reviewer, routed, placement_review,
                                                run_dir / "review" / "routed",
                                                taps=(s6a_summary or {}).get("tap_fill_after_ses"),
                                                authorized_new_zones=s6b_state.get("authorized_zones"))
    rooms_overlay = ((info.get("floorplan") or {}).get("rooms") or {}).get("rooms")
    page = gallery([Panel(f"{board.name} (reference)", reference_for_score, reference_evaluation),
                    Panel(f"{board.name} (placer v2, {mode})",
                          routed_board if routed_board is not None else placed, evaluation,
                          routed["metrics"] if routed else None, rooms=rooms_overlay)],
                   run_dir / "gallery.html", title=f"{board.name}: placer v2 vs expert")
    gates = [run_report.gate("legality_violations", evaluation["legality"]["strict_violations"], 0, "=="),
             run_report.gate("s0_s5_seconds", info["seconds_s0_s5"], time_gate_s, "<=")]
    if routed:
        gates += [g for g in routed["gates"] if g["name"] != "time_budget_s"]
    if placement_review is not None:
        gates[0] = run_report.gate("legality_violations",
                                   sum(f["kind"] == "new_placement_violation" for f in placement_review["findings"]), 0)
        gates.append(run_report.gate("placement_review_approved", placement_review["status"], "approved"))
        if route:
            gates.append(run_report.gate("routing_review_approved", routing_review["status"], "approved"))
    artifacts = {"run_dir": str(run_dir), "placed_board": str(out_board), "gallery": str(page)}
    if s6a_summary and s6a_summary.get("s6a_board"):
        artifacts["s6a_board"] = s6a_summary["s6a_board"]
    if routed and reviewer:
        artifacts["routed_board"] = routed["artifacts"]["routed_board"]
    sheet_centering_info = None
    if eff_strategy["center_on_sheet"] and reference.source.get("eda") == "kicad":
        # Center a copy, prove it is the reviewed board moved rigidly, then deliver the copy with an
        # approval that names it; the reviewed original stays next to it for audit.
        from ..centering import center_verified
        from ..io.kicad import KiCadAdapterError

        key = "routed_board" if artifacts.get("routed_board") else "placed_board"
        review_row = routing_review if key == "routed_board" else placement_review
        src_path = Path(artifacts[key])
        centered = run_dir / "centered" / src_path.name
        try:
            sheet_centering_info = center_verified(src_path, centered, run_dir / "centered" / "evidence")
        except (KiCadAdapterError, RuntimeError, OSError) as exc:
            sheet_centering_info = {"verified": False, "reasons": [str(exc)]}
        sheet_centering_info["source_artifact"] = quality.identity(src_path)
        if sheet_centering_info["verified"] and review_row is not None and review_row.get("status") == "approved":
            review_row["centered_from"] = review_row.get("artifact")
            review_row["artifact"] = quality.identity(centered)
            artifacts[f"{key}_uncentered"] = str(src_path)
            artifacts[key] = str(centered)
        elif sheet_centering_info["verified"]:
            artifacts["centered_board"] = str(centered)
        info["sheet_centering"] = sheet_centering_info
        gates.append(run_report.gate("sheet_centering_verified", sheet_centering_info["verified"], True))
    rep = run_report.build(
        kind="place_cluster" if cluster_refs is not None else "place_board",
        inputs={"board": board.source, "intent": intent_info, **({"board_artifact": source_identity} if source_identity else {})},
        config={"side_policy": side_policy, "mode": info["mode"], "seed": seed, "w_cross": problem.WEIGHT_SIGNAL * W_CROSS,
                "sa_moves_per_part": SA_MOVES_PER_PART, "floorplan": floorplan, "cluster_refs": cluster_refs,
                "s6a": s6a, "preserve_routing": preserve_routing, "keep_placement": keep_placement,
                "router_timeout_s": router_timeout_s,
                "silkscreen_policy": silkscreen_policy, "fab_profile": fab_profile,
                "strategy": eff_strategy},
        stages={"place": info, "s6a": s6a_summary,
                "s6b": ({k: v for k, v in s6b_state.items() if k != "authorized_zones"} or None),
                "route_check": {"run_report": str(route_root / "route" / "run_report.json")} if routed else None},
        metrics={**evaluation["metrics"], "pro_score": evaluation["pro_score"],
                 "pro_score_v2": evaluation["pro_score_v2"],
                 "routed_quality_v2": evaluation["routed_quality_v2"],
                 "acceptance_gates": evaluation["acceptance_gates"],
                 "fanout_escape": info["floorplan"]["escape"],
                 "route": routed["metrics"] if routed else None},
        gates=gates,
        failures=(routed["failures"] if routed else []) + [
            {"stage": "legality", "cause": f["kind"], "refs": f["refs"]}
            for f in evaluation["legality"]["findings"] if not f["fixed"]],
        artifacts=artifacts,
        **({"quality": {"placement": placement_review, "routing": routing_review}} if reviewer else {}),
        reference_evaluation=reference_evaluation if cold is not None or cluster_refs is not None else None,
    )
    if source_identity is not None and source_identity != quality.identity(src):
        raise RuntimeError("input board or project rules changed during placement review")
    run_report.write(rep, run_dir / "run_report.json")
    return rep


def _cluster_input(reference, refs: list[str], intent: dict | None = None) -> tuple:
    """Limit movable parts to the requested cluster while keeping zone definitions and layer roles intact."""
    requested = set(refs)
    if not requested or requested - {fp.ref for fp in reference.footprints}:
        raise ValueError("cluster must contain existing footprint references")
    anchors = problem.fixed_parts(reference, intent)
    regional = {ref for ref, row in (intent or {}).get("mechanical", {}).items()
                if row["value"]["mode"] == "region" and ref in requested and not reference.fp(ref).locked}
    if not (requested - set(anchors) or regional):
        raise ValueError("cluster has no movable footprint")
    board = reference.copy()
    board.placement_anchors = {fp.ref: anchors.get(fp.ref, "outside requested cluster") for fp in reference.footprints
                               if fp.ref not in requested or (fp.ref in anchors and fp.ref not in regional)}
    input_fill = copy.deepcopy(reference.zone_fill_by_layer_mm2)
    board.routing, board.routing_items, board.teardrops = {}, 0, 0
    board.zone_fill_by_layer_mm2 = {}
    for zone in board.zones:
        zone["filled"] = False
        zone["filled_area_mm2"] = {layer: 0.0 for layer in zone.get("layers", [])}
    return board, {
        "requested_refs": sorted(requested, key=model.natural_key),
        "outside_anchors": len(board.placement_anchors),
        "zones_preserved": len(board.zones),
        "zones_require_refill": bool(board.zones),
        "input_zone_fill_by_layer_mm2": input_fill,
    }


