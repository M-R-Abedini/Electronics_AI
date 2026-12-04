# SPDX-License-Identifier: MIT
"""Unified Senior-Engineer Placement & Routing Scorecard (Phase 0 Blind Benchmark).

Scores ANY KiCad board (human expert reference, Electronics_AI, kistack-polished,
or external router output injected back onto KiCad 10) on the exact same metrics:
- Legality, Pro Score v1, HPWL, MST crossings, regularity, board utilization
- Pin-level precision:
    * pad_polarity_backwards: 2-pin decaps/shunts whose GND pad sits closer to
      the target IC supply/signal pin than their supply/signal pad
    * via_gap: exact Shapely distance from each decap/ESD GND pad to the nearest
      DRC-legal GND via site (flagging > 1.2 mm)
    * blocked_ic_fronts: IC signal pins whose 0/+45/-45 deg fanout corridors
      (width = track + 2*clearance, length = 2.0 mm) are all blocked by
      other-net small passives
- 20-rule EMC/SI/PI/HV/instrumentation lint (`score` and `raw_score`)
- Optional post-route delta DRC, coverage, via count, and wirelength
"""

from __future__ import annotations

import math
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from ..ir import Board, Footprint, is_ground_net
from . import legality, score

VIA_GAP_LIMIT_MM = 1.2
FRONT_LEN_MM = 2.0
SMALL_PASSIVE_MAX_PADS = 4
IC_MIN_PADS = 8


def _is_small_passive(fp: Footprint) -> bool:
    if not (2 <= len(fp.pads) <= SMALL_PASSIVE_MAX_PADS):
        return False
    ref = fp.ref.upper()
    return ref.startswith(("C", "R", "L", "FB", "D")) and not ref.startswith(("CN", "CON"))


def _is_ic(fp: Footprint) -> bool:
    return len(fp.pads) >= IC_MIN_PADS and not fp.ref.upper().startswith(("J", "P", "H", "MH", "TP"))


def _pad_polygon(fp: Footprint, pad) -> Polygon:
    cx, cy = fp.pad_world(pad)
    w, h = max(0.05, float(pad.size[0])), max(0.05, float(pad.size[1]))
    ang = math.radians(float(fp.rotation) + float(pad.rotation))
    ca, sa = math.cos(ang), math.sin(ang)
    pts = []
    for dx, dy in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)):
        pts.append((cx + dx * ca - dy * sa, cy + dx * sa + dy * ca))
    return Polygon(pts)


def audit_pad_polarity(board: Board, intent: dict | None = None) -> dict[str, Any]:
    """Detect 2-pin decaps/shunts oriented backwards (GND pad closer to IC pin than supply/signal pad)."""
    ics = [fp for fp in board.footprints if _is_ic(fp)]
    by_ref = {fp.ref: fp for fp in board.footprints}
    ic_pads_by_net: dict[str, list[tuple[str, tuple[float, float]]]] = {}
    for ic in ics:
        for pad in ic.pads:
            if pad.net and not is_ground_net(pad.net):
                ic_pads_by_net.setdefault(pad.net, []).append((ic.ref, ic.pad_world(pad)))

    parts_intent = (intent or {}).get("parts") or {}
    checked = 0
    backwards: list[dict[str, Any]] = []

    for fp in board.footprints:
        if len(fp.pads) != 2 or not _is_small_passive(fp):
            continue
        gnd_pads = [p for p in fp.pads if p.net and is_ground_net(p.net)]
        sig_pads = [p for p in fp.pads if p.net and not is_ground_net(p.net)]
        if len(gnd_pads) != 1 or len(sig_pads) != 1:
            continue
        gp, sp = gnd_pads[0], sig_pads[0]
        gxy, sxy = fp.pad_world(gp), fp.pad_world(sp)

        # Prefer explicit intent target IC if available; otherwise nearest IC pin on sp.net
        target_ic = ((parts_intent.get(fp.ref) or {}).get("target") or {}).get("value", {}).get("ref")
        candidates: list[tuple[str, tuple[float, float]]] = []
        if target_ic and target_ic in by_ref:
            candidates = [
                (target_ic, by_ref[target_ic].pad_world(p))
                for p in by_ref[target_ic].pads
                if p.net == sp.net
            ]
        if not candidates:
            candidates = ic_pads_by_net.get(sp.net, [])
        if not candidates:
            continue

        # Pick nearest IC pin to the passive center
        ic_ref, txy = min(candidates, key=lambda item: math.dist((fp.x, fp.y), item[1]))
        d_sig = math.dist(sxy, txy)
        d_gnd = math.dist(gxy, txy)
        if min(d_sig, d_gnd) > 10.0:
            # Far bulk cap, not an IC-local decap/shunt
            continue
        checked += 1
        if d_gnd + 0.05 < d_sig:
            backwards.append({
                "ref": fp.ref,
                "target_ic": ic_ref,
                "net": sp.net,
                "sig_dist_mm": round(d_sig, 3),
                "gnd_dist_mm": round(d_gnd, 3),
                "penalty_mm": round(d_sig - d_gnd, 3),
            })

    return {
        "checked": checked,
        "backwards_count": len(backwards),
        "backwards_rate": round(len(backwards) / checked, 4) if checked else 0.0,
        "backwards": sorted(backwards, key=lambda r: -r["penalty_mm"])[:25],
    }


def audit_gnd_via_gaps(board: Board, *, limit_mm: float = VIA_GAP_LIMIT_MM) -> dict[str, Any]:
    """Compute exact Shapely distance from each local decap/ESD GND pad to nearest legal GND via site."""
    outline_poly = legality.board_polygon(board)
    if outline_poly is None or outline_poly.is_empty:
        return {"checked": 0, "failed_count": 0, "max_gap_mm": None, "failed": []}

    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    via_d = max(
        float(getattr(default_nc, "via_diameter", 0.5) or 0.5),
        float(board.rules.get("min_via_diameter") or 0.4),
    )
    clr = max(
        float(getattr(default_nc, "clearance", 0.15) or 0.15),
        float(board.rules.get("min_clearance") or 0.125),
    )
    edge_clr = float(board.rules.get("copper_edge_clearance") or 0.25)
    via_r = via_d / 2.0

    # Legal via center region inside board outline
    safe_board = outline_poly.buffer(-(edge_clr + via_r))
    if safe_board.is_empty:
        return {"checked": 0, "failed_count": 0, "max_gap_mm": None, "failed": []}

    # Collect all non-GND copper pads as via obstacles (inflated by clearance + via_r)
    other_pad_polys = []
    smd_gnd_pad_polys = []
    for fp in board.footprints:
        for pad in fp.pads:
            poly = _pad_polygon(fp, pad)
            if pad.net and is_ground_net(pad.net):
                if pad.kind == "smd":
                    smd_gnd_pad_polys.append(poly)
            else:
                other_pad_polys.append(poly)

    other_union = unary_union(other_pad_polys).buffer(clr + via_r) if other_pad_polys else None
    # Avoid placing a through-via directly on top of an SMD GND pad (standard non-VIPPO rule)
    smd_union = unary_union(smd_gnd_pad_polys).buffer(via_r * 0.8) if smd_gnd_pad_polys else None

    legal_region = safe_board
    if other_union is not None and not other_union.is_empty:
        legal_region = legal_region.difference(other_union)
    if smd_union is not None and not smd_union.is_empty:
        legal_region = legal_region.difference(smd_union)

    checked = 0
    gaps: list[float] = []
    failed: list[dict[str, Any]] = []

    for fp in board.footprints:
        if len(fp.pads) != 2 or not _is_small_passive(fp):
            continue
        gnd_pads = [p for p in fp.pads if p.net and is_ground_net(p.net)]
        sig_pads = [p for p in fp.pads if p.net and not is_ground_net(p.net)]
        if len(gnd_pads) != 1 or len(sig_pads) != 1:
            continue
        checked += 1
        gx, gy = fp.pad_world(gnd_pads[0])
        pt = Point(gx, gy)
        # Local query window (3 mm radius) for speed
        local_legal = legal_region.intersection(pt.buffer(3.0))
        if local_legal.is_empty:
            gap = 9.99
        else:
            gap = float(pt.distance(local_legal))
        gaps.append(gap)
        if gap > limit_mm:
            failed.append({
                "ref": fp.ref,
                "gnd_pad_xy": [round(gx, 3), round(gy, 3)],
                "via_gap_mm": round(gap, 3),
            })

    return {
        "checked": checked,
        "failed_count": len(failed),
        "limit_mm": limit_mm,
        "max_gap_mm": round(max(gaps), 3) if gaps else None,
        "median_gap_mm": round(sorted(gaps)[len(gaps) // 2], 3) if gaps else None,
        "failed": sorted(failed, key=lambda r: -r["via_gap_mm"])[:25],
    }


def audit_blocked_ic_fronts(board: Board, *, front_len_mm: float = FRONT_LEN_MM) -> dict[str, Any]:
    """Check 0/+45/-45 deg fanout corridors from perimeter IC signal pins against other-net passives."""
    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    track_w = float(getattr(default_nc, "track_width", 0.15) or 0.15)
    clr = float(getattr(default_nc, "clearance", 0.15) or 0.15)
    half_corridor = (track_w + 2.0 * clr) / 2.0

    # Pre-build passive pad polygons grouped by side
    passive_pads_by_side: dict[str, list[tuple[str, str | None, Polygon]]] = {"top": [], "bottom": []}
    for fp in board.footprints:
        if not _is_small_passive(fp):
            continue
        side = fp.side if fp.side in passive_pads_by_side else "top"
        for pad in fp.pads:
            passive_pads_by_side[side].append((fp.ref, pad.net, _pad_polygon(fp, pad)))

    checked_pins = 0
    blocked_pins: list[dict[str, Any]] = []

    for ic in board.footprints:
        if not _is_ic(ic):
            continue
        side = ic.side if ic.side in passive_pads_by_side else "top"
        # Compute IC pad centroid to determine outward escape direction for perimeter pins
        wpts = [ic.pad_world(p) for p in ic.pads]
        if not wpts:
            continue
        cx = sum(p[0] for p in wpts) / len(wpts)
        cy = sum(p[1] for p in wpts) / len(wpts)
        # Filter nearby passive pads within bounding radius + front_len_mm
        max_r = max(math.hypot(px - cx, py - cy) for px, py in wpts) + front_len_mm + 3.0
        nearby = [
            (ref, pnet, poly)
            for ref, pnet, poly in passive_pads_by_side[side]
            if ref != ic.ref and math.hypot(poly.centroid.x - cx, poly.centroid.y - cy) <= max_r
        ]
        if not nearby:
            continue

        for pad, (px, py) in zip(ic.pads, wpts):
            if not pad.net or is_ground_net(pad.net):
                continue
            dx, dy = px - cx, py - cy
            dist = math.hypot(dx, dy)
            if dist < 0.5:
                continue  # interior thermal pad or center BGA ball
            # Snap outward vector to nearest cardinal axis (left/right/top/bottom edge)
            if abs(dx) >= abs(dy):
                ux, uy = (1.0 if dx > 0 else -1.0), 0.0
            else:
                ux, uy = 0.0, (1.0 if dy > 0 else -1.0)
            checked_pins += 1
            base_ang = math.atan2(uy, ux)
            blocked_dirs = 0
            blockers: set[str] = set()
            for deg in (0.0, 45.0, -45.0):
                ang = base_ang + math.radians(deg)
                ex = px + math.cos(ang) * front_len_mm
                ey = py + math.sin(ang) * front_len_mm
                corridor = LineString([(px, py), (ex, ey)]).buffer(half_corridor, cap_style=2)
                hit = [ref for ref, pnet, poly in nearby if pnet != pad.net and corridor.intersects(poly)]
                if hit:
                    blocked_dirs += 1
                    blockers.update(hit)
            if blocked_dirs == 3:
                blocked_pins.append({
                    "ic": ic.ref,
                    "pin": pad.number,
                    "net": pad.net,
                    "blockers": sorted(blockers),
                })

    return {
        "checked_pins": checked_pins,
        "blocked_count": len(blocked_pins),
        "blocked_rate": round(len(blocked_pins) / checked_pins, 4) if checked_pins else 0.0,
        "blocked": blocked_pins[:30],
    }


def evaluate_senior_scorecard(
    board: Board,
    *,
    intent: dict | None = None,
    copper_board: Board | None = None,
    route_report: dict | None = None,
    fixed: set[str] | None = None,
) -> dict[str, Any]:
    """Produce the unified Senior-Engineer Scorecard for head-to-head blind benchmarks."""
    from ..intent import infer

    if intent is None:
        intent = infer.draft(board)
    route_metrics = (route_report or {}).get("metrics") if route_report else None
    route_drc = ((route_report or {}).get("stages") or {}).get("drc") if route_report else None
    ev = score.evaluate(board, route=None, fixed=fixed, intent=intent, copper_board=copper_board)
    polarity = audit_pad_polarity(board, intent)
    via_gaps = audit_gnd_via_gaps(board)
    fronts = audit_blocked_ic_fronts(board)

    m = ev["metrics"]
    decap_dist = (m.get("critical_loops") or {}).get("decap_pin_distance") or {}
    lint_rep = m.get("lint") or {}
    pro_placement = ev["pro_score"] or {}
    pro_v2_placement = ev.get("pro_score_v2") or {}
    pro_routed = score.pro_score(score.components(m, route_metrics)) if route_metrics else None
    pro_v2_routed = (
        score.pro_score_v2(score.components_v2(board, intent, m, route_metrics))
        if route_metrics else None
    )
    rq2_detail = (
        score.routed_quality_v2(pro_v2_placement.get("components") or {}, route_metrics, route_drc=route_drc)
        if route_metrics else None
    )
    gates_detail = score.acceptance_gates(
        board,
        ev["legality"],
        lint_rep,
        route_metrics,
        route_drc=route_drc,
        pol=polarity,
        vg={"checked": via_gaps["checked"], "pass_rate": (via_gaps["checked"] - via_gaps["failed_count"]) / via_gaps["checked"]}
        if via_gaps.get("checked") else None,
        fr=fronts,
    )
    leg_violations = int(ev["legality"].get("violations", 0))
    hpwl_dict = m.get("hpwl") or {}

    summary: dict[str, Any] = {
        "board": board.name,
        "footprints": len(board.footprints),
        "copper_layers": len(board.copper_layers),
        "legal": leg_violations == 0,
        "hard_violations": leg_violations,
        "legality_by_kind": dict(ev["legality"].get("by_kind") or {}),
        "pro_score_v1": pro_placement.get("score"),
        "pro_score_v1_routed": pro_routed.get("score") if pro_routed else None,
        "pro_score_v2": pro_v2_placement.get("score"),
        "pro_score_v2_routed": pro_v2_routed.get("score") if pro_v2_routed else None,
        "routed_quality_v2": rq2_detail.get("score") if rq2_detail else None,
        "pro_score_v2_components": pro_v2_placement.get("components"),
        "hpwl_mm": round(float(hpwl_dict.get("signal_mm", hpwl_dict.get("all_mm", 0.0))), 2),
        "hpwl_all_mm": round(float(hpwl_dict.get("all_mm", 0.0)), 2),
        "crossings": int((m.get("crossings") or {}).get("count", 0)),
        "crossings_per_edge": round(float((m.get("crossings") or {}).get("per_edge", 0.0)), 4),
        "regularity_pct": pro_placement.get("components", {}).get("regularity"),
        "decap_n": int(decap_dist.get("n") or 0),
        "decap_p50_mm": decap_dist.get("median_mm"),
        "decap_p90_mm": decap_dist.get("p90_mm"),
        "pad_polarity_checked": polarity["checked"],
        "pad_polarity_backwards": polarity["backwards_count"],
        "via_gap_checked": via_gaps["checked"],
        "via_gap_failed": via_gaps["failed_count"],
        "via_gap_max_mm": via_gaps["max_gap_mm"],
        "ic_fronts_checked": fronts["checked_pins"],
        "ic_fronts_blocked": fronts["blocked_count"],
        "lint_score": lint_rep.get("score"),
        "lint_raw_score": lint_rep.get("raw_score"),
        "lint_critical_errors": lint_rep.get("critical_errors"),
    }
    if route_metrics:
        summary.update({
            "route_coverage": route_metrics.get("coverage"),
            "route_unrouted": route_metrics.get("unrouted"),
            "route_vias": route_metrics.get("vias"),
            "route_length_mm": route_metrics.get("track_length_mm"),
            "route_seconds": route_metrics.get("seconds_total"),
            "timing_summary": route_metrics.get("timing_summary"),
            "drc_router_caused": ((route_report or {}).get("stages", {}).get("drc") or {}).get("router_caused"),
            "drc_new_non_routing": ((route_report or {}).get("stages", {}).get("drc") or {}).get("new_non_routing"),
        })

    return {
        "summary": summary,
        "details": {
            "legality": ev["legality"],
            "pad_polarity": polarity,
            "via_gaps": via_gaps,
            "ic_fronts": fronts,
            "routed_quality_v2": rq2_detail,
            "acceptance_gates": gates_detail,
            "lint": {
                "score": lint_rep.get("score"),
                "raw_score": lint_rep.get("raw_score"),
                "critical_errors": lint_rep.get("critical_errors"),
                "finding_count": len(lint_rep.get("findings") or ()),
            },
        },
    }
