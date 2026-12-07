# SPDX-License-Identifier: MIT
"""Mains-first outer-layer pre-routing for high-clearance AC mains nets (S6a stage).

High-voltage AC mains nets (AC_L, AC_L_FUSED, AC_N, MAINS, LINE, NEUTRAL) carry the widest
track width (>= 0.8-1.0 mm per IEC 61010-1 / IPC-2152 fusing margin) AND the largest clearance
corridors (1.5-2.5+ mm). When left to a general rip-up router alongside narrower 0.4-0.5 mm nets,
narrower nets often consume the wide outer-layer corridors first and force mains traces onto thin
inner copper or 0.14 mm neckdown.

``plan_mains_highways`` routes eligible AC mains nets FIRST on alternating outer copper layers
(F.Cu / B.Cu) using octilinear A* with exact segment-to-obstacle clearance verification against
all pads, NPTH mounting holes, rule-area keepouts, board outline margins, and prior fixed copper.
"""

from __future__ import annotations

import heapq
import math
import re
from typing import Any

from ..eval.emc_safety import hv_power_and_switch_nets
from ..eval.legality import rule_area_rects
from ..ir import Board, Footprint, Pad

MAINS_TARGET_WIDTH_MM = 1.0
MAINS_MIN_SMD_PAD_MM = 0.60
MAINS_DEFAULT_CLR_MM = 1.60
MAINS_LN_CLR_MM = 2.55
NPTH_HV_CLR_MM = 6.15
GRID_STEP_MM = 0.50
MAX_ASTAR_EXPANSIONS = 6_000

_PRIMARY_CLASS_RE = re.compile(r"(HV|MAINS|PRIMARY|AUX_PRI)", re.IGNORECASE)
_PRIMARY_NET_RE = re.compile(r"(AUX|PRI_|FLY_|HV_|AC_|RCD_|V_SENSE)", re.IGNORECASE)
_MAINS_NEUTRAL_RE = re.compile(r"(?:^|[/_-])(AC_?N\w*|MAINS_?N\w*|NEUTRAL\w*)(?:$|[/_-])", re.IGNORECASE)


def _is_opposite_mains_polarity(net_a: str, net_b: str, mains_set: set[str]) -> bool:
    """True when one net is AC Line (L) and the other is AC Neutral (N) (requires 2.5+ mm L-N clearance)."""
    if net_a not in mains_set or net_b not in mains_set:
        return False
    a_n = bool(_MAINS_NEUTRAL_RE.search(net_a))
    b_n = bool(_MAINS_NEUTRAL_RE.search(net_b))
    return a_n != b_n


def _seg_pt_dist(x0: float, y0: float, x1: float, y1: float, px: float, py: float) -> float:
    dx, dy = x1 - x0, y1 - y0
    l2 = dx * dx + dy * dy
    u = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / l2))
    return math.hypot(px - (x0 + u * dx), py - (y0 + u * dy))


def _seg_seg_dist(
    ax0: float, ay0: float, ax1: float, ay1: float,
    bx0: float, by0: float, bx1: float, by1: float,
) -> float:
    def _ccw(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p3[1] - p1[1]) * (p2[0] - p1[0]) - (p2[1] - p1[1]) * (p3[0] - p1[0])

    a, b, c, d = (ax0, ay0), (ax1, ay1), (bx0, by0), (bx1, by1)
    d1, d2 = _ccw(a, b, c), _ccw(a, b, d)
    d3, d4 = _ccw(c, d, a), _ccw(c, d, b)
    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)):
        return 0.0
    return min(
        _seg_pt_dist(ax0, ay0, ax1, ay1, bx0, by0),
        _seg_pt_dist(ax0, ay0, ax1, ay1, bx1, by1),
        _seg_pt_dist(bx0, by0, bx1, by1, ax0, ay0),
        _seg_pt_dist(bx0, by0, bx1, by1, ax1, ay1),
    )


def _pad_on_layer(fp: Footprint, pad: Pad, canon_layer: str) -> bool:
    if pad.kind in ("thru_hole", "np_thru_hole"):
        return True
    if pad.layers:
        return canon_layer in pad.layers or any(lyr.endswith(canon_layer) for lyr in pad.layers)
    return (fp.side == "F" and canon_layer == "F.Cu") or (fp.side == "B" and canon_layer == "B.Cu")


def _mst_edges(pts: list[tuple[float, float]]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    if len(pts) < 2:
        return []
    used = [False] * len(pts)
    used[0] = True
    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for _ in range(len(pts) - 1):
        best_d = math.inf
        best_pair: tuple[int, int] | None = None
        for i, pi in enumerate(pts):
            if not used[i]:
                continue
            for j, pj in enumerate(pts):
                if used[j]:
                    continue
                d = math.hypot(pi[0] - pj[0], pi[1] - pj[1])
                if d < best_d:
                    best_d = d
                    best_pair = (i, j)
        if best_pair is None:
            break
        u, v = best_pair
        used[v] = True
        edges.append((pts[u], pts[v]))
    return edges


def _mains_safe_width(board: Board, net_name: str, target_mm: float = MAINS_TARGET_WIDTH_MM) -> float | None:
    smd_min = target_mm
    for fp in board.footprints:
        for pad in fp.pads:
            if pad.net != net_name or pad.kind != "smd":
                continue
            smd_min = min(smd_min, float(pad.size[0]), float(pad.size[1]))
    if smd_min < MAINS_MIN_SMD_PAD_MM:
        return None
    return round(min(target_mm, smd_min) * 20.0) / 20.0


def _chamfer_90deg_corners(
    pts: list[tuple[float, float]],
    seg_ok: Any,
    *,
    pullback_mm: float = 0.60,
    min_leg_mm: float = 0.80,
) -> list[tuple[float, float]]:
    """Replace sharp (~90 deg or sharper) interior bends with obstacle-safe 45-degree miters.

    Only applies a miter at vertex ``i`` when both incident segments are >= ``min_leg_mm``,
    the interior angle is <= 95 deg, the clamped pullback is >= 0.25 mm, and all three
    resulting segments pass ``seg_ok`` without intruding into any clearance obstacle.
    """
    if len(pts) < 3:
        return pts
    out: list[tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts) - 1):
        p_prev = out[-1]
        p_cur = pts[i]
        p_nxt = pts[i + 1]
        vx1, vy1 = p_prev[0] - p_cur[0], p_prev[1] - p_cur[1]
        vx2, vy2 = p_nxt[0] - p_cur[0], p_nxt[1] - p_cur[1]
        l1 = math.hypot(vx1, vy1)
        l2 = math.hypot(vx2, vy2)
        if l1 < min_leg_mm or l2 < min_leg_mm:
            out.append(p_cur)
            continue
        cos_a = max(-1.0, min(1.0, (vx1 * vx2 + vy1 * vy2) / (l1 * l2)))
        ang_deg = math.degrees(math.acos(cos_a))
        if ang_deg > 95.0:
            out.append(p_cur)
            continue
        d = min(pullback_mm, 0.35 * l1, 0.35 * l2)
        if d < 0.25:
            out.append(p_cur)
            continue
        pa = (round(p_cur[0] + (vx1 / l1) * d, 4), round(p_cur[1] + (vy1 / l1) * d, 4))
        pb = (round(p_cur[0] + (vx2 / l2) * d, 4), round(p_cur[1] + (vy2 / l2) * d, 4))
        if (
            seg_ok(p_prev[0], p_prev[1], pa[0], pa[1])
            and seg_ok(pa[0], pa[1], pb[0], pb[1])
            and seg_ok(pb[0], pb[1], p_nxt[0], p_nxt[1])
        ):
            out.append(pa)
            out.append(pb)
        else:
            out.append(p_cur)
    out.append(pts[-1])
    return out


def _route_single_layer_branch(
    board: Board,
    net_name: str,
    canon_layer: str,
    width_mm: float,
    src_xy: tuple[float, float],
    dst_xy: tuple[float, float],
    *,
    mains_set: set[str],
    hv_set: set[str],
    base_clr_mm: float,
    ln_clr_mm: float,
    fixed: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    x0_b, y0_b, x1_b, y1_b = board.outline_box
    edge_margin = max(0.60, float(board.rules.get("copper_edge_clearance") or 0.50))
    hw = 0.5 * width_mm
    gx0 = max(x0_b + edge_margin + hw, min(src_xy[0], dst_xy[0]) - 14.0)
    gy0 = max(y0_b + edge_margin + hw, min(src_xy[1], dst_xy[1]) - 14.0)
    gx1 = min(x1_b - edge_margin - hw, max(src_xy[0], dst_xy[0]) + 14.0)
    gy1 = min(y1_b - edge_margin - hw, max(src_xy[1], dst_xy[1]) + 14.0)
    if gx1 <= gx0 + GRID_STEP_MM or gy1 <= gy0 + GRID_STEP_MM:
        return None

    # Classify primary-domain nets so secondary/isolated nets keep 8.1 mm reinforced clearance
    # while primary-side LV nets (FLY_BPP, V_SENSE_MID, etc.) use the intra-primary HV clearance.
    net_to_nc = {n.name: n.netclass for n in board.nets}
    primary_nets: set[str] = set(hv_set) | set(mains_set)
    for n in board.nets:
        if _PRIMARY_CLASS_RE.search(n.netclass) or _PRIMARY_NET_RE.search(n.name):
            primary_nets.add(n.name)

    # Build obstacle disks, segments, and rule-area boxes within local search ROI
    obs_disks: list[tuple[float, float, float]] = []
    for fp in board.footprints:
        for pad, (px, py) in fp.pads_world():
            if pad.net == net_name:
                continue
            if not _pad_on_layer(fp, pad, canon_layer):
                continue
            if not (gx0 - 12.0 <= px <= gx1 + 12.0 and gy0 - 12.0 <= py <= gy1 + 12.0):
                continue
            if pad.kind == "np_thru_hole" and pad.drill:
                r = 0.5 * max(float(pad.drill[0]), float(pad.drill[1]))
                clr = NPTH_HV_CLR_MM
            else:
                sx, sy = float(pad.size[0]), float(pad.size[1])
                r = 0.5 * max(sx, sy)
                pnet = pad.net or ""
                if _is_opposite_mains_polarity(net_name, pnet, mains_set):
                    clr = ln_clr_mm
                elif pnet in primary_nets or (pnet in net_to_nc and _PRIMARY_CLASS_RE.search(net_to_nc[pnet])):
                    clr = base_clr_mm
                elif pnet:
                    clr = max(base_clr_mm, 8.10)
                else:
                    clr = base_clr_mm
            obs_disks.append((px, py, r + clr))

    obs_segs: list[tuple[float, float, float, float, float]] = []
    for item in fixed:
        inet = item.get("net") or ""
        if inet == net_name:
            continue
        clr = ln_clr_mm if _is_opposite_mains_polarity(net_name, inet, mains_set) else base_clr_mm
        if "points" in item:
            if item.get("layer") != canon_layer:
                continue
            pts = item["points"]
            ihw = 0.5 * float(item.get("width") or 0.2)
            for k in range(len(pts) - 1):
                obs_segs.append((float(pts[k][0]), float(pts[k][1]), float(pts[k + 1][0]), float(pts[k + 1][1]), ihw + clr))
        elif "x" in item and "y" in item:
            vr = 0.5 * float(item.get("diameter") or 0.6)
            obs_disks.append((float(item["x"]), float(item["y"]), vr + clr))

    ko_boxes: list[tuple[float, float, float, float]] = []
    for ra in board.rule_areas:
        ko = ra.get("keepout") or {}
        if not ko.get("tracks", False):
            continue
        lyrs = set(ra.get("layers") or ())
        if lyrs and canon_layer not in lyrs:
            continue
        for kx0, ky0, kx1, ky1 in rule_area_rects(ra):
            ko_boxes.append((kx0, ky0, kx1, ky1))

    nx = int((gx1 - gx0) / GRID_STEP_MM) + 1
    ny = int((gy1 - gy0) / GRID_STEP_MM) + 1
    if nx * ny > 45_000:
        return None

    def _pt_ok(x: float, y: float) -> bool:
        if math.hypot(x - src_xy[0], y - src_xy[1]) < 0.75 or math.hypot(x - dst_xy[0], y - dst_xy[1]) < 0.75:
            return True
        for kx0, ky0, kx1, ky1 in ko_boxes:
            if kx0 - hw - 0.10 <= x <= kx1 + hw + 0.10 and ky0 - hw - 0.10 <= y <= ky1 + hw + 0.10:
                return False
        for ox, oy, rad in obs_disks:
            lim = rad + hw + 0.04
            dx = x - ox
            if dx >= lim or dx <= -lim:
                continue
            dy = y - oy
            if dy >= lim or dy <= -lim:
                continue
            if dx * dx + dy * dy < lim * lim:
                return False
        for sx0, sy0, sx1, sy1, sclr in obs_segs:
            if _seg_pt_dist(sx0, sy0, sx1, sy1, x, y) < sclr + hw + 0.04:
                return False
        return True

    def _seg_ok(ax: float, ay: float, bx: float, by: float) -> bool:
        for kx0, ky0, kx1, ky1 in ko_boxes:
            if max(ax, bx) >= kx0 - hw - 0.08 and min(ax, bx) <= kx1 + hw + 0.08 and max(ay, by) >= ky0 - hw - 0.08 and min(ay, by) <= ky1 + hw + 0.08:
                steps = max(2, int(math.hypot(bx - ax, by - ay) / 0.30) + 1)
                for s in range(steps + 1):
                    px = ax + (bx - ax) * s / steps
                    py = ay + (by - ay) * s / steps
                    if kx0 - hw - 0.08 <= px <= kx1 + hw + 0.08 and ky0 - hw - 0.08 <= py <= ky1 + hw + 0.08:
                        return False
        for ox, oy, rad in obs_disks:
            if _seg_pt_dist(ax, ay, bx, by, ox, oy) < rad + hw - 0.03:
                return False
        for sx0, sy0, sx1, sy1, sclr in obs_segs:
            if _seg_seg_dist(ax, ay, bx, by, sx0, sy0, sx1, sy1) < sclr + hw - 0.03:
                return False
        return True

    si = (max(0, min(nx - 1, round((src_xy[0] - gx0) / GRID_STEP_MM))),
          max(0, min(ny - 1, round((src_xy[1] - gy0) / GRID_STEP_MM))))
    ti = (max(0, min(nx - 1, round((dst_xy[0] - gx0) / GRID_STEP_MM))),
          max(0, min(ny - 1, round((dst_xy[1] - gy0) / GRID_STEP_MM))))

    cache: dict[tuple[int, int], bool] = {}

    def _cell_ok(ix: int, iy: int) -> bool:
        key = (ix, iy)
        if key not in cache:
            cache[key] = _pt_ok(gx0 + ix * GRID_STEP_MM, gy0 + iy * GRID_STEP_MM)
        return cache[key]

    dirs = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
            (1, 1, 1.4142), (1, -1, 1.4142), (-1, 1, 1.4142), (-1, -1, 1.4142))
    pq: list[tuple[float, float, int, int, int]] = [(math.hypot(ti[0] - si[0], ti[1] - si[1]), 0.0, si[0], si[1], -1)]
    best: dict[tuple[int, int], float] = {si: 0.0}
    parent: dict[tuple[int, int], tuple[int, int]] = {}
    found: tuple[int, int] | None = None
    expansions = 0
    while pq and expansions < MAX_ASTAR_EXPANSIONS:
        _f, g, cx, cy, pdir = heapq.heappop(pq)
        if (cx, cy) == ti:
            found = (cx, cy)
            break
        if g > best.get((cx, cy), 1e18) + 1e-6:
            continue
        expansions += 1
        for di, (dx, dy, cost) in enumerate(dirs):
            px, py = cx + dx, cy + dy
            if not (0 <= px < nx and 0 <= py < ny) or not _cell_ok(px, py):
                continue
            turn = 0.15 if (pdir >= 0 and pdir != di) else 0.0
            ng = g + cost + turn
            if ng < best.get((px, py), 1e18):
                best[(px, py)] = ng
                parent[(px, py)] = (cx, cy)
                heapq.heappush(pq, (ng + math.hypot(ti[0] - px, ti[1] - py), ng, px, py, di))

    if found is None:
        return None
    chain: list[tuple[int, int]] = []
    cur = found
    while cur in parent:
        chain.append(cur)
        cur = parent[cur]
    chain.append(si)
    chain.reverse()

    pts = [src_xy] + [(round(gx0 + ix * GRID_STEP_MM, 4), round(gy0 + iy * GRID_STEP_MM, 4)) for ix, iy in chain[1:-1]] + [dst_xy]
    # Safe collinear collapse
    simp = [pts[0]]
    i = 0
    while i < len(pts) - 1:
        j = i + 1
        while j + 1 < len(pts):
            ax, ay = pts[i]
            bx, by = pts[j]
            cx, cy = pts[j + 1]
            if abs((bx - ax) * (cy - by) - (by - ay) * (cx - bx)) < 1e-4 and _seg_ok(ax, ay, cx, cy):
                j += 1
            else:
                break
        simp.append(pts[j])
        i = j

    # Chamfer sharp ~90-degree bends into obstacle-safe 45-degree miters
    simp = _chamfer_90deg_corners(simp, _seg_ok)

    tracks: list[dict[str, Any]] = []
    for k in range(len(simp) - 1):
        ax, ay = simp[k]
        bx, by = simp[k + 1]
        if math.hypot(bx - ax, by - ay) < 1e-4:
            continue
        if not _seg_ok(ax, ay, bx, by):
            return None
        tracks.append({
            "kind": "track",
            "net": net_name,
            "layer": canon_layer,
            "width": width_mm,
            "points": [(round(ax, 4), round(ay, 4)), (round(bx, 4), round(by, 4))],
            "locked": True,
        })
    return tracks or None


def plan_mains_highways(
    board: Board,
    intent: dict | None = None,
    *,
    fixed: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pre-route eligible PTH/outer AC mains nets on alternating outer layers (F.Cu / B.Cu).

    Only activates on boards that contain high-clearance (>= 1.2 mm) AC mains nets with >= 2 pads.
    Returns ``{"copper": [...], "rows": [...]}`` matching ``s6a.plan`` conventions.
    """
    ordered = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    if len(ordered) < 2:
        return {"copper": [], "rows": []}
    outer_layers = [ordered[0], ordered[-1]]
    groups = hv_power_and_switch_nets(board, intent)
    mains_set = groups["mains_ac"]
    hv_set = groups["hv_all"]
    if not mains_set:
        return {"copper": [], "rows": []}

    # Only activate when the board genuinely has high-clearance mains/HV netclasses (>= 1.2 mm)
    nc_by_name = {nc.name: nc for nc in board.netclasses}
    net_to_nc = {n.name: n.netclass for n in board.nets}
    max_hv_clr = max(
        (float(nc_by_name[net_to_nc[n]].clearance) for n in mains_set if n in net_to_nc and net_to_nc[n] in nc_by_name),
        default=0.0,
    )
    if max_hv_clr < 1.2:
        return {"copper": [], "rows": []}

    base_clr = max(MAINS_DEFAULT_CLR_MM, max_hv_clr + 0.06)
    ln_clr = max(MAINS_LN_CLR_MM, base_clr)

    # Collect eligible AC mains nets:
    # - All-PTH mains nets can route on either outer layer (F.Cu / B.Cu)
    # - Mixed PTH + single-outer-side SMD mains nets (e.g. THT fuse -> SMD bridge rectifier)
    #   route on that outer SMD layer at SMD-safe width (capped at narrow pad dimension).
    candidates: list[tuple[int, str, float, list[tuple[float, float]], list[str]]] = []
    for nname in sorted(mains_set):
        pads_xy: list[tuple[float, float]] = []
        smd_outer_layers: set[str] = set()
        unsupported_pad = False
        for fp in board.footprints:
            for pad, pt in fp.pads_world():
                if pad.net != nname:
                    continue
                if pad.kind == "thru_hole":
                    pads_xy.append(pt)
                elif pad.kind == "smd":
                    pad_outer = [lyr for lyr in outer_layers if _pad_on_layer(fp, pad, lyr)]
                    if len(pad_outer) != 1:
                        unsupported_pad = True
                        break
                    smd_outer_layers.add(pad_outer[0])
                    pads_xy.append(pt)
                else:
                    unsupported_pad = True
                    break
            if unsupported_pad:
                break
        if unsupported_pad or len(pads_xy) < 2 or len(smd_outer_layers) > 1:
            continue
        w = _mains_safe_width(board, nname)
        if w is None:
            continue
        if smd_outer_layers:
            allowed = [next(iter(smd_outer_layers))]
            # Route single-layer-constrained mains nets after flexible all-PTH nets OR before?
            # Put constrained nets at priority 0 only if few pins; actually put all-PTH (flexible)
            # aware of constrained layers so AC_L and AC_L_FUSED naturally land on opposite outer layers!
            prio = 0
        else:
            allowed = list(outer_layers)
            prio = 1
        candidates.append((prio, nname, w, pads_xy, allowed))

    if not candidates:
        return {"copper": [], "rows": []}

    # Route single-side-constrained nets first (only 1 valid outer layer), then flexible all-PTH
    # nets preferring the opposite/less-used outer layer to avoid same-layer L-N clearance jams.
    candidates.sort(key=lambda item: (item[0], item[1]))

    acc_fixed = list(fixed or ())
    copper: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    layer_usage: dict[str, int] = {lyr: 0 for lyr in outer_layers}
    for _prio, nname, width_mm, pts, allowed in candidates:
        ordered_cands = sorted(allowed, key=lambda lyr: (layer_usage.get(lyr, 0), outer_layers.index(lyr)))
        edges = _mst_edges(pts)
        routed_net: list[dict[str, Any]] = []
        chosen_layer: str | None = None
        for cand_layer in ordered_cands:
            trial_tracks: list[dict[str, Any]] = []
            ok = True
            for src_xy, dst_xy in edges:
                got = _route_single_layer_branch(
                    board, nname, cand_layer, width_mm, src_xy, dst_xy,
                    mains_set=mains_set, hv_set=hv_set,
                    base_clr_mm=base_clr, ln_clr_mm=ln_clr,
                    fixed=acc_fixed,
                )
                if got is None:
                    ok = False
                    break
                trial_tracks.extend(got)
            if ok and trial_tracks:
                routed_net = trial_tracks
                chosen_layer = cand_layer
                break
        if routed_net and chosen_layer:
            copper.extend(routed_net)
            acc_fixed.extend(routed_net)
            layer_usage[chosen_layer] = layer_usage.get(chosen_layer, 0) + 1
            tot_len = sum(
                math.hypot(t["points"][1][0] - t["points"][0][0], t["points"][1][1] - t["points"][0][1])
                for t in routed_net
            )
            rows.append({
                "net": nname,
                "layer": chosen_layer,
                "width_mm": width_mm,
                "branches": len(edges),
                "length_mm": round(tot_len, 2),
                "routed": True,
            })
        else:
            rows.append({
                "net": nname,
                "layer": ordered_cands[0],
                "width_mm": width_mm,
                "branches": len(edges),
                "routed": False,
            })
    return {"copper": copper, "rows": rows}


_FUSE_AMP_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*A\b", re.IGNORECASE)
_HEAVY_CONN_RE = re.compile(
    r"(SolderWire|TerminalBlock|Screw|Blade|Faston|Spade|BusBar|Power_Conn|XT\d{2}|Anderson|2\.5sqmm|4sqmm|6sqmm)",
    re.IGNORECASE,
)
_GATE_HINT_RE = re.compile(r"(?:^|[/_.-])(G|GATE|MOSLED|DRV|PWM)(?:$|[/_.-])", re.IGNORECASE)


def outer_copper_oz(board: Board) -> dict[str, float]:
    """Return ``{canonical_layer: copper_oz}`` parsed from board stackup (defaults to 1.0 oz)."""
    ordered = [cl for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    by_name = {cl.name: cl.canonical for cl in ordered}
    oz_map: dict[str, float] = {cl.canonical: 1.0 for cl in ordered}
    for sl in getattr(board.stackup, "layers", ()) or ():
        if sl.type == "copper" and sl.thickness_mm and sl.thickness_mm > 0.0:
            canon = by_name.get(sl.name, sl.name)
            if canon in oz_map:
                oz_map[canon] = round(float(sl.thickness_mm) / 0.035, 3)
    return oz_map


def _is_heavy_terminal(fp: Footprint) -> bool:
    if fp.prefix in ("J", "P", "X", "TB", "CN", "CON"):
        if _HEAVY_CONN_RE.search(f"{fp.value} {fp.lib_id}"):
            return True
        if any(max(float(p.size[0]), float(p.size[1])) >= 3.2 for p in fp.pads if p.kind != "np_thru_hole"):
            return True
    return False


def _is_power_switch(fp: Footprint) -> bool:
    from ..eval.emc_safety import _POWER_SEMI_PKG_RE

    return (
        fp.prefix == "Q"
        and len(fp.pads) >= 3
        and (bool(_POWER_SEMI_PKG_RE.search(f"{fp.value} {fp.lib_id}")) or (fp.courtyard_area or 0.0) >= 20.0)
    )


def _is_gate_pad(board: Board, qfp: Footprint, pad: Pad) -> bool:
    """Identify the low-current Gate/Base control pin of a power transistor (never a heavy trunk)."""
    if not pad.net:
        return True
    if pad.function and _GATE_HINT_RE.search(pad.function):
        return True
    if _GATE_HINT_RE.search(pad.net):
        return True
    # Standard TO-220-3 / TO-263 / TO-247 / D2PAK pin 1 is Gate when connected to a 2-pin resistor/driver
    return str(pad.number) == "1" and any(
        fp.prefix in ("R", "U", "IC") and fp.ref != qfp.ref and pad.net in fp.nets
        for fp in board.footprints
    )


def infer_high_current_nets(
    board: Board,
    intent: dict | None = None,
) -> dict[str, dict[str, Any]]:
    """Infer high-current (>= 3 A) power-backbone nets and IPC-2152 outer trunk widths from first principles.

    Sources (100% general, zero board-name hardcoding):
    1. Explicit ``intent["nets"][net]["current_a"]`` declarations.
    2. Fuse-series physics (``F*`` fuse rating >= 3 A, UL/IEC 80% continuous derating) propagated across
       heavy series elements (fuses, power switches Q* drain/source, sub-ohm power shunts, heavy terminals).
    3. Switched-load return paths: any net shared between a power switch Q* (non-gate pad) and a heavy
       wire/screw terminal carries the board's fused power-rail current (or 6 A baseline if unfused).
    """
    from ..intent.infer import _parse_ohms
    from .fanout import ipc2152_track_width

    oz_map = outer_copper_oz(board)
    ordered = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    outer_oz = max((oz_map.get(ordered[0], 1.0), oz_map.get(ordered[-1], 1.0))) if ordered else 1.0

    net_amps: dict[str, float] = {}
    # 1. Explicit intent current_a declarations
    for nname, meta in ((intent or {}).get("nets") or {}).items():
        if not isinstance(meta, dict):
            continue
        cur = meta.get("current_a")
        val = cur.get("value") if isinstance(cur, dict) else cur
        if val is not None and float(val) >= 3.0:
            net_amps[nname] = max(net_amps.get(nname, 0.0), float(val))

    # 2. Fuse current ratings -> UL/IEC 80% continuous nominal operating current
    board_power_amps = 0.0
    for fp in board.footprints:
        if fp.prefix != "F" and "fuse" not in fp.lib_id.lower():
            continue
        m = _FUSE_AMP_RE.search(f"{fp.value} {fp.description}")
        if not m:
            continue
        fuse_a = float(m.group(1))
        if fuse_a < 3.0:
            continue
        cont_a = round(0.80 * fuse_a, 2)
        board_power_amps = max(board_power_amps, cont_a)
        for p in fp.pads:
            if p.net and p.kind != "np_thru_hole":
                net_amps[p.net] = max(net_amps.get(p.net, 0.0), cont_a)

    # 3. Propagate across low-impedance power shunts (<= 0.25 Ohm)
    for _ in range(2):
        changed = False
        for fp in board.footprints:
            if fp.prefix != "R" or len(fp.pads) < 2:
                continue
            ohms = _parse_ohms(fp.value or "")
            if ohms is None or ohms > 0.25:
                continue
            hi = max((net_amps.get(p.net or "", 0.0) for p in fp.pads), default=0.0)
            if hi >= 3.0:
                for p in fp.pads:
                    if p.net and net_amps.get(p.net, 0.0) < hi:
                        net_amps[p.net] = hi
                        changed = True
        if not changed:
            break

    # 4. Power-switch (Q* drain/source) <-> heavy wire/screw terminal load return nets
    heavy_term_nets: set[str] = set()
    for fp in board.footprints:
        if _is_heavy_terminal(fp):
            for p in fp.pads:
                if p.net and p.kind != "np_thru_hole":
                    heavy_term_nets.add(p.net)

    for fp in board.footprints:
        if not _is_power_switch(fp):
            continue
        sw_amps = max(board_power_amps, 6.0 if heavy_term_nets else 0.0)
        if sw_amps < 3.0:
            continue
        for p in fp.pads:
            if not p.net or p.kind == "np_thru_hole" or _is_gate_pad(board, fp, p):
                continue
            if p.net in heavy_term_nets:
                net_amps[p.net] = max(net_amps.get(p.net, 0.0), sw_amps)

    if not net_amps:
        return {}

    # Identify heavy power-carrying pads per candidate net (excluding microamp sense/LED taps)
    out: dict[str, dict[str, Any]] = {}
    for nname, amps in sorted(net_amps.items()):
        heavy_pads: list[tuple[Footprint, Pad, tuple[float, float]]] = []
        seen_fp_net: set[tuple[str, str]] = set()
        for fp in board.footprints:
            is_fuse = fp.prefix == "F" or "fuse" in fp.lib_id.lower()
            is_sw = _is_power_switch(fp)
            is_term = _is_heavy_terminal(fp)
            is_shunt = fp.prefix == "R" and (_parse_ohms(fp.value or "") or 999.0) <= 0.25
            if not (is_fuse or is_sw or is_term or is_shunt):
                continue
            # For multi-pin fuse/D2PAK tabs with parallel same-net pads, pick the pad closest to
            # the other heavy endpoints (or group by footprint so we route footprint-to-footprint).
            matching = [
                (p, pt)
                for p, pt in fp.pads_world()
                if p.net == nname and p.kind != "np_thru_hole" and not (is_sw and _is_gate_pad(board, fp, p))
            ]
            if not matching:
                continue
            # Prefer largest pad (e.g. D2PAK thermal drain tab); tie-break equal-area parallel pins
            # (e.g. D2PAK-7 Source pins 2,3,5,6,7) by maximum clearance from foreign pads on the same footprint.
            foreign_pts = [
                opt
                for op, opt in fp.pads_world()
                if op.net and op.net != nname and op.kind != "np_thru_hole"
            ]

            def _pad_rank(item: tuple[Pad, tuple[float, float]], fpts: list[tuple[float, float]] = foreign_pts) -> tuple[float, float]:
                p_obj, p_xy = item
                area = round(float(p_obj.size[0]) * float(p_obj.size[1]), 3)
                fdist = min((math.hypot(p_xy[0] - fx, p_xy[1] - fy) for fx, fy in fpts), default=100.0)
                return (area, round(fdist, 3))

            best_p, best_pt = max(matching, key=_pad_rank)
            if (fp.ref, nname) not in seen_fp_net:
                seen_fp_net.add((fp.ref, nname))
                heavy_pads.append((fp, best_p, best_pt))
        if len(heavy_pads) < 2:
            continue
        # Target IPC-2152 outer-layer trunk width at conservative industrial dT = 15 C, capped at 4.5 mm
        w_ipc = ipc2152_track_width(amps, copper_oz=outer_oz, delta_t_c=15.0, internal=False)
        target_w = round(min(4.5, max(1.5, w_ipc)) * 10.0) / 10.0
        out[nname] = {
            "current_a": amps,
            "outer_oz": outer_oz,
            "ipc2152_width_mm": round(w_ipc, 3),
            "target_width_mm": target_w,
            "heavy_pads": heavy_pads,
        }
    return out


def _plan_tapered_launch(
    board: Board,
    net_name: str,
    canon_layer: str,
    fp: Footprint,
    pad: Pad,
    pad_xy: tuple[float, float],
    dst_xy: tuple[float, float],
    trunk_w: float,
    clr_mm: float,
    fixed: list[dict[str, Any]],
) -> tuple[tuple[float, float], list[dict[str, Any]]] | None:
    """Return ``(launch_xy, exit_tracks)`` where ``trunk_w`` clears all foreign pads on ``canon_layer``.

    When a heavy power pad sits on tight pin pitch (e.g. TO-220-3 at 2.54 mm pitch), stepping
    outward 2.0-4.0 mm at pad-safe width ``w_exit`` before widening to ``trunk_w`` avoids
    shorting adjacent pins while keeping the full trunk wide everywhere else.
    """
    x0_b, y0_b, x1_b, y1_b = board.outline_box
    edge_margin = max(0.55, float(board.rules.get("copper_edge_clearance") or 0.50))

    # Build local foreign pad obstacle disks on canon_layer
    foreign: list[tuple[float, float, float]] = []
    for ofp in board.footprints:
        for opad, (ox, oy) in ofp.pads_world():
            if opad.net == net_name or not _pad_on_layer(ofp, opad, canon_layer):
                continue
            # Ignore netless paste/mechanical sub-pads on the same footprint (e.g. D2PAK paste tiles)
            if not opad.net and opad.kind == "smd" and ofp.ref == fp.ref:
                continue
            if math.hypot(ox - pad_xy[0], oy - pad_xy[1]) > 16.0:
                continue
            r = 0.5 * max(float(opad.size[0]), float(opad.size[1]))
            if opad.kind == "np_thru_hole" and opad.drill:
                r = 0.5 * max(float(opad.drill[0]), float(opad.drill[1]))
            foreign.append((ox, oy, r))

    def _pt_clear(px: float, py: float, width_mm: float) -> bool:
        hw = 0.5 * width_mm
        if not (x0_b + edge_margin + hw <= px <= x1_b - edge_margin - hw and y0_b + edge_margin + hw <= py <= y1_b - edge_margin - hw):
            return False
        for ox, oy, r in foreign:
            if math.hypot(px - ox, py - oy) < hw + r + clr_mm:
                return False
        for item in fixed:
            if (item.get("net") or "") == net_name:
                continue
            if "points" in item and item.get("layer") == canon_layer:
                ihw = 0.5 * float(item.get("width") or 0.2)
                pts = item["points"]
                for k in range(len(pts) - 1):
                    if _seg_pt_dist(pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1], px, py) < hw + ihw + clr_mm:
                        return False
            elif "x" in item and "y" in item:
                vr = 0.5 * float(item.get("diameter") or 0.6)
                if math.hypot(px - float(item["x"]), py - float(item["y"])) < hw + vr + clr_mm:
                    return False
        return True

    def _seg_clear(a: tuple[float, float], b: tuple[float, float], width_mm: float) -> bool:
        hw = 0.5 * width_mm
        for ox, oy, r in foreign:
            if _seg_pt_dist(a[0], a[1], b[0], b[1], ox, oy) < hw + r + clr_mm:
                return False
        for item in fixed:
            if (item.get("net") or "") == net_name:
                continue
            if "points" in item and item.get("layer") == canon_layer:
                ihw = 0.5 * float(item.get("width") or 0.2)
                pts = item["points"]
                for k in range(len(pts) - 1):
                    if _seg_seg_dist(a[0], a[1], b[0], b[1], pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1]) < hw + ihw + clr_mm:
                        return False
            elif "x" in item and "y" in item:
                vr = 0.5 * float(item.get("diameter") or 0.6)
                if _seg_pt_dist(a[0], a[1], b[0], b[1], float(item["x"]), float(item["y"])) < hw + vr + clr_mm:
                    return False
        return True

    # Already clear at full trunk width right at pad center? Zero neckdown needed!
    if _pt_clear(pad_xy[0], pad_xy[1], trunk_w):
        return pad_xy, []

    # Compute max safe exit width from pad geometry and nearest foreign neighbor
    pad_min = min(float(pad.size[0]), float(pad.size[1]))
    pad_span = max(float(pad.size[0]), float(pad.size[1]))
    min_gap = min((math.hypot(pad_xy[0] - ox, pad_xy[1] - oy) - r for ox, oy, r in foreign), default=10.0)
    w_exit = min(trunk_w, max(0.6, round((min(pad_span, 2.0 * (min_gap - clr_mm - 0.08))) * 10.0) / 10.0))
    if pad.kind == "smd" and pad_min < w_exit:
        w_exit = max(0.55, round(pad_min * 10.0) / 10.0)

    # Try 8 octilinear exit directions, preferring directions toward dst_xy
    dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, 0.7071), (-0.7071, -0.7071)]
    vx, vy = dst_xy[0] - pad_xy[0], dst_xy[1] - pad_xy[1]
    vlen = math.hypot(vx, vy) or 1.0
    dirs.sort(key=lambda d: -(d[0] * vx + d[1] * vy) / vlen)

    for step_mm in (2.5, 3.5, 5.0, 7.0, 9.5):
        for dx, dy in dirs:
            lx = round(pad_xy[0] + dx * step_mm, 4)
            ly = round(pad_xy[1] + dy * step_mm, 4)
            if _pt_clear(lx, ly, trunk_w) and _seg_clear(pad_xy, (lx, ly), w_exit):
                stub = {
                    "net": net_name,
                    "layer": canon_layer,
                    "width": w_exit,
                    "points": [pad_xy, (lx, ly)],
                }
                return (lx, ly), [stub]
    return None


def _route_power_trunk_branch(
    board: Board,
    net_name: str,
    canon_layer: str,
    width_mm: float,
    src_xy: tuple[float, float],
    dst_xy: tuple[float, float],
    *,
    clr_mm: float,
    fixed: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """Octilinear A* branch router for high-current DC outer-layer trunks using exact board netclass clearances."""
    x0_b, y0_b, x1_b, y1_b = board.outline_box
    edge_margin = max(0.55, float(board.rules.get("copper_edge_clearance") or 0.50))
    hw = 0.5 * width_mm
    gx0 = max(x0_b + edge_margin + hw, min(src_xy[0], dst_xy[0]) - 16.0)
    gy0 = max(y0_b + edge_margin + hw, min(src_xy[1], dst_xy[1]) - 16.0)
    gx1 = min(x1_b - edge_margin - hw, max(src_xy[0], dst_xy[0]) + 16.0)
    gy1 = min(y1_b - edge_margin - hw, max(src_xy[1], dst_xy[1]) + 16.0)
    if gx1 <= gx0 + GRID_STEP_MM or gy1 <= gy0 + GRID_STEP_MM:
        return None

    obs_disks: list[tuple[float, float, float]] = []
    for fp in board.footprints:
        for pad, (px, py) in fp.pads_world():
            if pad.net == net_name or not _pad_on_layer(fp, pad, canon_layer):
                continue
            if not pad.net and pad.kind == "smd":
                continue
            if not (gx0 - 10.0 <= px <= gx1 + 10.0 and gy0 - 10.0 <= py <= gy1 + 10.0):
                continue
            if pad.kind == "np_thru_hole" and pad.drill:
                r = 0.5 * max(float(pad.drill[0]), float(pad.drill[1]))
                pclr = max(clr_mm, float(board.rules.get("hole_clearance") or 0.50))
            else:
                r = 0.5 * max(float(pad.size[0]), float(pad.size[1]))
                pclr = clr_mm
            obs_disks.append((px, py, r + pclr))

    obs_segs: list[tuple[float, float, float, float, float]] = []
    for item in fixed:
        inet = item.get("net") or ""
        if inet == net_name:
            continue
        if "points" in item:
            if item.get("layer") != canon_layer:
                continue
            pts = item["points"]
            ihw = 0.5 * float(item.get("width") or 0.2)
            for k in range(len(pts) - 1):
                obs_segs.append((float(pts[k][0]), float(pts[k][1]), float(pts[k + 1][0]), float(pts[k + 1][1]), ihw + clr_mm))
        elif "x" in item and "y" in item:
            vr = 0.5 * float(item.get("diameter") or 0.6)
            obs_disks.append((float(item["x"]), float(item["y"]), vr + clr_mm))

    ko_boxes: list[tuple[float, float, float, float]] = []
    for ra in board.rule_areas:
        ko = ra.get("keepout") or {}
        if not ko.get("tracks", False):
            continue
        if canon_layer not in set(ra.get("layers") or ()):
            continue
        for kx0, ky0, kx1, ky1 in rule_area_rects(ra, pad_mm=hw + 0.1):
            ko_boxes.append((kx0, ky0, kx1, ky1))

    def _seg_ok(ax: float, ay: float, bx: float, by: float) -> bool:
        for rx0, ry0, rx1, ry1 in ko_boxes:
            if max(ax, bx) >= rx0 and min(ax, bx) <= rx1 and max(ay, by) >= ry0 and min(ay, by) <= ry1:
                return False
        for ox, oy, rad in obs_disks:
            if _seg_pt_dist(ax, ay, bx, by, ox, oy) < hw + rad:
                return False
        for sx0, sy0, sx1, sy1, rad in obs_segs:
            if _seg_seg_dist(ax, ay, bx, by, sx0, sy0, sx1, sy1) < hw + rad:
                return False
        return True

    # Fast straight-line or L-bend check first before full A*
    if _seg_ok(src_xy[0], src_xy[1], dst_xy[0], dst_xy[1]):
        return [{"net": net_name, "layer": canon_layer, "width": width_mm, "points": [src_xy, dst_xy]}]

    step = 1.0  # 1.0 mm coarse grid ideal for 2.5-4.5 mm heavy power trunks
    nx = max(2, round((gx1 - gx0) / step) + 1)
    ny = max(2, round((gy1 - gy0) / step) + 1)

    def _to_grid(pt: tuple[float, float]) -> tuple[int, int]:
        return (
            max(0, min(nx - 1, round((pt[0] - gx0) / step))),
            max(0, min(ny - 1, round((pt[1] - gy0) / step))),
        )

    def _to_xy(ix: int, iy: int) -> tuple[float, float]:
        return (round(gx0 + ix * step, 4), round(gy0 + iy * step, 4))

    s_g = _to_grid(src_xy)
    d_g = _to_grid(dst_xy)
    start_xy = _to_xy(*s_g)
    end_xy = _to_xy(*d_g)
    if not _seg_ok(src_xy[0], src_xy[1], start_xy[0], start_xy[1]) or not _seg_ok(end_xy[0], end_xy[1], dst_xy[0], dst_xy[1]):
        return None

    open_h: list[tuple[float, float, int, int, int]] = [(math.hypot(d_g[0] - s_g[0], d_g[1] - s_g[1]) * step, 0.0, s_g[0], s_g[1], -1)]
    g_best: dict[tuple[int, int], float] = {s_g: 0.0}
    parent: dict[tuple[int, int], tuple[int, int] | None] = {s_g: None}
    dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
    expansions = 0

    while open_h and expansions < MAX_ASTAR_EXPANSIONS:
        _f, g, cx, cy, prev_d = heapq.heappop(open_h)
        if g > g_best.get((cx, cy), math.inf) + 1e-6:
            continue
        if (cx, cy) == d_g:
            path_g = []
            cur: tuple[int, int] | None = d_g
            while cur is not None:
                path_g.append(cur)
                cur = parent[cur]
            path_g.reverse()
            raw_pts = [src_xy, *[_to_xy(ix, iy) for ix, iy in path_g], dst_xy]
            # Simplify collinear vertices
            simp: list[tuple[float, float]] = [raw_pts[0]]
            for pt in raw_pts[1:]:
                if math.hypot(pt[0] - simp[-1][0], pt[1] - simp[-1][1]) < 1e-3:
                    continue
                if len(simp) >= 2:
                    a, b = simp[-2], simp[-1]
                    cross = abs((b[0] - a[0]) * (pt[1] - b[1]) - (b[1] - a[1]) * (pt[0] - b[0]))
                    if cross < 1e-3:
                        simp[-1] = pt
                        continue
                simp.append(pt)
            return [
                {"net": net_name, "layer": canon_layer, "width": width_mm, "points": [simp[k], simp[k + 1]]}
                for k in range(len(simp) - 1)
                if math.hypot(simp[k + 1][0] - simp[k][0], simp[k + 1][1] - simp[k][1]) > 1e-3
            ]
        expansions += 1
        cxy = _to_xy(cx, cy)
        for d_idx, (dx, dy) in enumerate(dirs):
            nx_i, ny_i = cx + dx, cy + dy
            if not (0 <= nx_i < nx and 0 <= ny_i < ny):
                continue
            step_cost = step * (1.41421356 if dx and dy else 1.0)
            bend_pen = 0.25 if prev_d >= 0 and prev_d != d_idx else 0.0
            ng = g + step_cost + bend_pen
            if ng >= g_best.get((nx_i, ny_i), math.inf) - 1e-6:
                continue
            nxy = _to_xy(nx_i, ny_i)
            if not _seg_ok(cxy[0], cxy[1], nxy[0], nxy[1]):
                continue
            g_best[(nx_i, ny_i)] = ng
            parent[(nx_i, ny_i)] = (cx, cy)
            h = math.hypot(d_g[0] - nx_i, d_g[1] - ny_i) * step
            heapq.heappush(open_h, (ng + h, ng, nx_i, ny_i, d_idx))
    return None


def _tie_parallel_heavy_pads(
    board: Board,
    net_name: str,
    canon_layer: str,
    fp: Footprint,
    clr_mm: float,
    fixed: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Tie parallel same-net pads on a single power footprint (e.g. 4-pin fuse blades or D2PAK source pins)."""
    is_sw = _is_power_switch(fp)
    matching = [
        (p, pt)
        for p, pt in fp.pads_world()
        if p.net == net_name and p.kind != "np_thru_hole"
        and _pad_on_layer(fp, p, canon_layer)
        and not (is_sw and _is_gate_pad(board, fp, p))
    ]
    if len(matching) < 2:
        return []
    # Keep distinct physical centers
    pts: list[tuple[float, float]] = []
    min_pad_dim = 10.0
    all_pth = True
    for p, pt in matching:
        if any(math.hypot(pt[0] - q[0], pt[1] - q[1]) < 0.05 for q in pts):
            continue
        pts.append(pt)
        min_pad_dim = min(min_pad_dim, float(p.size[0]), float(p.size[1]))
        if p.kind != "thru_hole":
            all_pth = False
    if len(pts) < 2:
        return []
    tie_w = round(min(1.6 if all_pth else 0.75, max(0.5, min_pad_dim * 0.85)) * 20.0) / 20.0
    # Foreign obstacles on this footprint/layer within 12 mm
    foreign: list[tuple[float, float, float]] = []
    cx = sum(q[0] for q in pts) / len(pts)
    cy = sum(q[1] for q in pts) / len(pts)
    for ofp in board.footprints:
        for opad, (ox, oy) in ofp.pads_world():
            if opad.net == net_name or not _pad_on_layer(ofp, opad, canon_layer):
                continue
            if not opad.net and opad.kind == "smd":
                continue
            if math.hypot(ox - cx, oy - cy) > 14.0:
                continue
            r = 0.5 * max(float(opad.size[0]), float(opad.size[1]))
            if opad.kind == "np_thru_hole" and opad.drill:
                r = 0.5 * max(float(opad.drill[0]), float(opad.drill[1]))
            foreign.append((ox, oy, r))
    hw = 0.5 * tie_w
    tracks: list[dict[str, Any]] = []
    for a, b in _mst_edges(pts):
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 10.0:
            continue
        ok = True
        for ox, oy, r in foreign:
            if _seg_pt_dist(a[0], a[1], b[0], b[1], ox, oy) < hw + r + clr_mm:
                ok = False
                break
        if ok:
            for item in fixed:
                if (item.get("net") or "") == net_name:
                    continue
                if "points" in item and item.get("layer") == canon_layer:
                    ihw = 0.5 * float(item.get("width") or 0.2)
                    ipts = item["points"]
                    for k in range(len(ipts) - 1):
                        if _seg_seg_dist(a[0], a[1], b[0], b[1], ipts[k][0], ipts[k][1], ipts[k + 1][0], ipts[k + 1][1]) < hw + ihw + clr_mm:
                            ok = False
                            break
                if not ok:
                    break
        if ok:
            tracks.append({"net": net_name, "layer": canon_layer, "width": tie_w, "points": [a, b]})
    return tracks


def plan_high_current_trunks(
    board: Board,
    intent: dict | None = None,
    *,
    fixed: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pre-route IPC-2152 outer-layer heavy copper trunks for high-current (>= 3 A) power paths.

    Routes strictly between heavy power pads (fuse, power switch drain/source, shunt, wire terminals)
    with tapered pad-entry neckdown only where pin pitch demands it, straps parallel same-net fuse/MOSFET
    pads together, and adds dual-side parallel outer straps on all-PTH high-current branches when clear.
    """
    ordered = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    if len(ordered) < 2:
        return {"copper": [], "rows": []}
    outer_layers = [ordered[0], ordered[-1]]
    hc_nets = infer_high_current_nets(board, intent)
    if not hc_nets:
        return {"copper": [], "rows": []}

    acc_fixed = list(fixed or ())
    copper: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    layer_usage: dict[str, int] = {lyr: 0 for lyr in outer_layers}

    for nname, info in sorted(hc_nets.items(), key=lambda kv: (-kv[1]["current_a"], kv[0])):
        heavy_pads = info["heavy_pads"]
        target_w = float(info["target_width_mm"])
        nc = board.netclass_of(nname)
        clr_mm = max(float(nc.clearance or 0.25), float(board.rules.get("min_clearance") or 0.20)) + 0.08

        # Determine legal outer layers (if any heavy pad is SMD on one outer side, lock to that side)
        smd_layers: set[str] = set()
        for fp, pad, _pt in heavy_pads:
            if pad.kind == "smd":
                side_l = "F.Cu" if fp.side == "F" else "B.Cu"
                smd_layers.add(side_l)
        if len(smd_layers) > 1:
            continue
        allowed = [next(iter(smd_layers))] if smd_layers else sorted(outer_layers, key=lambda lyr: (layer_usage[lyr], outer_layers.index(lyr)))

        # Build MST edges between heavy pads
        pts = [pt for _fp, _pad, pt in heavy_pads]
        pt_to_info = {pt: (fp, pad) for fp, pad, pt in heavy_pads}
        edges = _mst_edges(pts)

        routed_tracks: list[dict[str, Any]] = []
        chosen_layer: str | None = None
        chosen_width = target_w
        # Try target width, then graceful 85% / 70% fallback (never below 2.0 mm when target >= 2.5 mm)
        width_trials = [target_w]
        if target_w >= 2.5:
            width_trials.append(round(target_w * 0.85 * 10.0) / 10.0)
            width_trials.append(max(2.0, round(target_w * 0.70 * 10.0) / 10.0))

        for cand_w in width_trials:
            for cand_layer in allowed:
                trial_tracks: list[dict[str, Any]] = []
                trial_fixed = list(acc_fixed)
                ok = True
                for src_xy, dst_xy in edges:
                    sfp, spad = pt_to_info[src_xy]
                    dfp, dpad = pt_to_info[dst_xy]
                    src_launch = _plan_tapered_launch(board, nname, cand_layer, sfp, spad, src_xy, dst_xy, cand_w, clr_mm, trial_fixed)
                    if src_launch is None:
                        ok = False
                        break
                    s_pt, s_stubs = src_launch
                    dst_launch = _plan_tapered_launch(board, nname, cand_layer, dfp, dpad, dst_xy, s_pt, cand_w, clr_mm, trial_fixed + s_stubs)
                    if dst_launch is None:
                        ok = False
                        break
                    d_pt, d_stubs = dst_launch
                    trunk = _route_power_trunk_branch(
                        board, nname, cand_layer, cand_w, s_pt, d_pt, clr_mm=clr_mm, fixed=trial_fixed + s_stubs + d_stubs
                    )
                    if trunk is None:
                        ok = False
                        break
                    branch_all = s_stubs + trunk + d_stubs
                    trial_tracks.extend(branch_all)
                    trial_fixed.extend(branch_all)
                if ok and trial_tracks:
                    routed_tracks = trial_tracks
                    chosen_layer = cand_layer
                    chosen_width = cand_w
                    break
            if routed_tracks:
                break

        if routed_tracks and chosen_layer:
            # Tie parallel same-net heavy pads (e.g. 4-pin fuse blades) on chosen_layer
            tie_tracks: list[dict[str, Any]] = []
            for fp, _pad, _pt in heavy_pads:
                ties = _tie_parallel_heavy_pads(board, nname, chosen_layer, fp, clr_mm, acc_fixed + routed_tracks + tie_tracks)
                tie_tracks.extend(ties)
            routed_tracks.extend(tie_tracks)

            # On >=4-layer boards with all-PTH high-current branches (>= 8 A), also try a parallel
            # opposite-outer-layer strap to double ampacity and minimize I^2*R drop.
            opp_layer = outer_layers[1] if chosen_layer == outer_layers[0] else outer_layers[0]
            if len(ordered) >= 4 and not smd_layers and float(info["current_a"]) >= 8.0:
                opp_tracks: list[dict[str, Any]] = []
                opp_fixed = list(acc_fixed) + list(routed_tracks)
                opp_ok = True
                opp_w = round(chosen_width * 0.85 * 10.0) / 10.0
                for src_xy, dst_xy in edges:
                    sfp, spad = pt_to_info[src_xy]
                    dfp, dpad = pt_to_info[dst_xy]
                    s_l = _plan_tapered_launch(board, nname, opp_layer, sfp, spad, src_xy, dst_xy, opp_w, clr_mm, opp_fixed)
                    if s_l is None:
                        opp_ok = False
                        break
                    s_pt, s_st = s_l
                    d_l = _plan_tapered_launch(board, nname, opp_layer, dfp, dpad, dst_xy, s_pt, opp_w, clr_mm, opp_fixed + s_st)
                    if d_l is None:
                        opp_ok = False
                        break
                    d_pt, d_st = d_l
                    tr = _route_power_trunk_branch(
                        board, nname, opp_layer, opp_w, s_pt, d_pt, clr_mm=clr_mm, fixed=opp_fixed + s_st + d_st
                    )
                    if tr is None:
                        opp_ok = False
                        break
                    opp_tracks.extend(s_st + tr + d_st)
                    opp_fixed.extend(s_st + tr + d_st)
                if opp_ok and opp_tracks:
                    for fp, _pad, _pt in heavy_pads:
                        opp_tracks.extend(_tie_parallel_heavy_pads(board, nname, opp_layer, fp, clr_mm, opp_fixed + opp_tracks))
                    routed_tracks.extend(opp_tracks)

            copper.extend(routed_tracks)
            acc_fixed.extend(routed_tracks)
            layer_usage[chosen_layer] = layer_usage.get(chosen_layer, 0) + 1
            tot_len = sum(
                math.hypot(t["points"][1][0] - t["points"][0][0], t["points"][1][1] - t["points"][0][1])
                for t in routed_tracks
            )
            rows.append({
                "net": nname,
                "current_a": info["current_a"],
                "outer_oz": info["outer_oz"],
                "layer": chosen_layer,
                "width_mm": chosen_width,
                "target_width_mm": target_w,
                "branches": len(edges),
                "length_mm": round(tot_len, 2),
                "routed": True,
            })
        else:
            rows.append({
                "net": nname,
                "current_a": info["current_a"],
                "outer_oz": info["outer_oz"],
                "layer": allowed[0],
                "width_mm": target_w,
                "target_width_mm": target_w,
                "branches": len(edges),
                "routed": False,
            })
    return {"copper": copper, "rows": rows}
