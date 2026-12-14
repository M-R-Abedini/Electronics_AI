# SPDX-License-Identifier: MIT
"""Coarse-grid PathFinder routability estimator (plan F5).

Wraps ``placer_core.pathfinder_estimate`` with board-derived edge capacities:
effective signal-layer count (discounting mixed planes and excluding pure planes),
track pitch, board outline masking, and pad blockage.
Provides both a congestion summary and per-part cell-inflation margins for hotspots.
"""

from __future__ import annotations

import math

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep

from ..ir import ROLE_MIN_NET_FRACTION, ROLE_POUR_FRACTION, Board
from . import legality, metrics

CAPACITY_EFFICIENCY = 0.55  # declared: vias, pads, and turns consume ~45% of raw tracks/cell
MAX_GRID_DIM = 72
SPLIT_PLANE_WEIGHT = 0.25  # declared: inner split-plane layers carry limited signal capacity


def _layer_zone_areas(board: Board, cl) -> dict[str, float]:
    """Per-net copper pour area on *cl*, falling back to zone outline polygons on unfilled boards."""
    fills = board.zone_fill_by_layer_mm2.get(cl.name) or board.zone_fill_by_layer_mm2.get(cl.canonical)
    if fills:
        return fills
    by_net: dict[str, list[Polygon]] = {}
    targets = {cl.name, cl.canonical}
    for zone in board.zones:
        net = zone.get("net") or ""
        if not net or not zone.get("outline"):
            continue
        if not (set(zone.get("layers") or ()) & targets):
            continue
        poly = Polygon(zone["outline"][0], zone["outline"][1:])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if not poly.is_empty:
            by_net.setdefault(net, []).append(poly)
    return {net: float(unary_union(polys).area) for net, polys in by_net.items()}


def _signal_layer_weights(board: Board) -> dict[str, float]:
    """Per-copper-layer signal routing capacity weight (outer/signal=1.0, split-plane=0.25, full-plane=0.0)."""
    n_layers = len(board.copper_layers)
    if n_layers == 0:
        return {"F.Cu": 1.0}
    if n_layers <= 2:
        return {cl.canonical: 1.0 for cl in board.copper_layers}
    area = board.board_area_mm2 or 0.0
    last = n_layers - 1
    weights: dict[str, float] = {}
    for cl in board.copper_layers:
        if cl.index == 0 or cl.index == last:
            weights[cl.canonical] = 1.0
            continue
        fills = _layer_zone_areas(board, cl)
        counted = {n: a for n, a in fills.items() if n and area and a / area >= ROLE_MIN_NET_FRACTION}
        frac = sum(counted.values()) / area if area else 0.0
        if frac < ROLE_POUR_FRACTION:
            weights[cl.canonical] = 1.0
        elif len(counted) >= 2:
            weights[cl.canonical] = SPLIT_PLANE_WEIGHT
        else:
            weights[cl.canonical] = 0.0
    return weights


def _effective_signal_layers(board: Board) -> float:
    """Routing-invariant signal layer count derived from stackup + zone pours (not existing tracks)."""
    return max(1.0, sum(_signal_layer_weights(board).values()))


def _rule_area_blocked_layers(board: Board, area_layers: list[str] | tuple[str, ...]) -> set[str]:
    """Resolve KiCad rule-area layer specs (exact, canonical, '*.Cu', 'F&B.Cu') to canonical layer names."""
    raw = set(area_layers or ())
    if not raw:
        return set()
    by_name = {cl.name: cl.canonical for cl in board.copper_layers}
    all_canon = {cl.canonical for cl in board.copper_layers}
    if "*.Cu" in raw:
        return set(all_canon)
    out: set[str] = set()
    for lyr in raw:
        if lyr == "F&B.Cu":
            if "F.Cu" in all_canon:
                out.add("F.Cu")
            if "B.Cu" in all_canon:
                out.add("B.Cu")
        elif lyr in by_name:
            out.add(by_name[lyr])
        elif lyr in all_canon:
            out.add(lyr)
    return out


def _plane_nets(board: Board) -> set[str]:
    """Routing-invariant set of nets carried by full/split copper pours."""
    area = board.board_area_mm2 or 0.0
    if not area:
        return metrics.zone_nets(board)
    last = len(board.copper_layers) - 1
    out: set[str] = set()
    for cl in board.copper_layers:
        fills = _layer_zone_areas(board, cl)
        counted = {n: a for n, a in fills.items() if n and a / area >= ROLE_MIN_NET_FRACTION}
        if not counted or sum(counted.values()) / area < ROLE_POUR_FRACTION:
            continue
        if 0 < cl.index < last:
            out.update(counted)
        else:
            top = max(counted.items(), key=lambda kv: (kv[1], kv[0]))[0]
            out.add(top)
    return out


def _track_pitch(board: Board) -> float:
    default = next((c for c in board.netclasses if c.name == "Default"), None)
    track_w = max(board.rules.get("min_track_width", 0.0), default.track_width if default else 0.15)
    clear = max(board.rules.get("min_clearance", 0.0), default.clearance if default else 0.15)
    return max(track_w + clear, 0.15)


def _grid_spec(board: Board, pitch: float) -> tuple[float, float, float, int, int] | None:
    box = board.outline_box
    if box is None:
        return None
    x0, y0, x1, y1 = box
    w, h = max(x1 - x0, 1e-3), max(y1 - y0, 1e-3)
    cell = max(1.0, 2.0 * pitch, max(w, h) / MAX_GRID_DIM)
    nx = max(1, math.ceil(w / cell))
    ny = max(1, math.ceil(h / cell))
    return x0, y0, cell, nx, ny


def estimate(board: Board, *, iterations: int = 8, capacity_scale: float = 1.0) -> dict:
    """Run Rust PathFinder global routing on ``board`` and return overflow + hotspots.

    ``capacity_scale`` (< 1.0) probes near-saturation regions (e.g. 0.85 highlights cells above
    85% edge utilization) without changing the default routing-congestion score.
    """
    pitch = _track_pitch(board)
    spec = _grid_spec(board, pitch)
    if spec is None:
        return {"available": False}

    try:
        import placer_core
        pf_fn = placer_core.pathfinder_estimate
    except (ImportError, AttributeError):
        return {"available": False}

    x0, y0, cell, nx, ny = spec
    layer_weights = _signal_layer_weights(board)
    sig_layers = max(1.0, sum(layer_weights.values()))
    scale = max(0.25, min(1.0, float(capacity_scale)))
    base_cap = max(1.0, sig_layers * (cell / pitch) * CAPACITY_EFFICIENCY * scale)

    outline = legality.board_polygon(board)
    outline_prep = prep(outline) if outline is not None else None
    inside = [True] * (nx * ny)
    if outline_prep is not None:
        for gy in range(ny):
            cy = y0 + (gy + 0.5) * cell
            for gx in range(nx):
                cx = x0 + (gx + 0.5) * cell
                if not outline_prep.covers(Point(cx, cy)):
                    inside[gy * nx + gx] = False

    # Pad blockage reduces local edge capacity proportionally to pad footprint / track pitch.
    # Also ensure cells holding real pads remain marked inside so boundary-pad discretization
    # never orphans edge-connector pins.
    cell_block = [0.0] * (nx * ny)
    for fp in board.footprints:
        for pad, (px, py) in fp.pads_world():
            gx = min(nx - 1, max(0, int((px - x0) // cell)))
            gy = min(ny - 1, max(0, int((py - y0) // cell)))
            inside[gy * nx + gx] = True
            layer_factor = sig_layers if pad.kind in ("thru_hole", "np_thru_hole") else 1.0
            span = max(pad.size[0], pad.size[1]) / pitch
            cell_block[gy * nx + gx] += 0.25 * layer_factor * min(span, cell / pitch)

    # Rasterize locked copper tracks into local channel blockage so pre-routed/locked buses
    # consume real routing capacity.
    name_to_canon = {cl.name: cl.canonical for cl in board.copper_layers}
    for trk in (board.routing or {}).get("tracks") or ():
        if not trk.get("locked"):
            continue
        canon = name_to_canon.get(trk.get("layer", ""), trk.get("layer", ""))
        if layer_weights.get(canon, 0.0) <= 0.0:
            continue
        pts = trk.get("points") or ()
        if len(pts) < 2:
            continue
        tr_w = float(trk.get("width") or pitch)
        tr_cost = max(0.5, (tr_w + board.rules.get("min_clearance", 0.15)) / pitch) * 0.5
        for k in range(len(pts) - 1):
            ax, ay = float(pts[k][0]), float(pts[k][1])
            bx, by = float(pts[k + 1][0]), float(pts[k + 1][1])
            steps = max(1, math.ceil(math.hypot(bx - ax, by - ay) / (0.5 * cell)))
            seen_cells: set[int] = set()
            for s in range(steps + 1):
                t = s / steps
                gx = min(nx - 1, max(0, int((ax + t * (bx - ax) - x0) // cell)))
                gy = min(ny - 1, max(0, int((ay + t * (by - ay) - y0) // cell)))
                cidx = gy * nx + gx
                if cidx not in seen_cells:
                    seen_cells.add(cidx)
                    cell_block[cidx] += tr_cost

    # Pre-build track-keepout and via-keepout polygons per rule area so physically impassable
    # keepouts zero out blocked signal layers (setting cap=0.0 when all signal layers are blocked).
    track_keepouts: list[tuple[set[str], object, tuple[float, float, float, float]]] = []
    via_keepouts: list[tuple[object, tuple[float, float, float, float]]] = []
    for area in board.rule_areas:
        ko = area.get("keepout") or {}
        if not (ko.get("tracks") or ko.get("vias")):
            continue
        blocked_lyrs = _rule_area_blocked_layers(board, area.get("layers") or ())
        if not blocked_lyrs:
            continue
        for poly in legality.rule_area_polygons(area):
            if poly.is_empty:
                continue
            p_prep = prep(poly)
            p_bounds = poly.bounds
            if ko.get("tracks"):
                track_keepouts.append((blocked_lyrs, p_prep, p_bounds))
            elif ko.get("vias"):
                via_keepouts.append((p_prep, p_bounds))

    def _edge_cap(ax: float, ay: float, bx: float, by: float, blk: float) -> float:
        avail_layers = sig_layers
        via_scale = 1.0
        if track_keepouts or via_keepouts:
            ex0, ex1 = (ax, bx) if ax <= bx else (bx, ax)
            ey0, ey1 = (ay, by) if ay <= by else (by, ay)
            seg = LineString([(ax, ay), (bx, by)])
            blocked_here: set[str] = set()
            for b_lyrs, p_prep, (px0, py0, px1, py1) in track_keepouts:
                if ex1 < px0 or ex0 > px1 or ey1 < py0 or ey0 > py1:
                    continue
                if p_prep.intersects(seg):
                    blocked_here.update(b_lyrs)
            if blocked_here:
                blocked_w = sum(layer_weights.get(lyr, 0.0) for lyr in blocked_here)
                avail_layers = max(0.0, sig_layers - blocked_w)
                if avail_layers <= 1e-6:
                    return 0.0
            for p_prep, (px0, py0, px1, py1) in via_keepouts:
                if ex1 < px0 or ex0 > px1 or ey1 < py0 or ey0 > py1:
                    continue
                if p_prep.intersects(seg):
                    via_scale = 0.8
                    break
        eff_base = base_cap * (avail_layers / sig_layers) * via_scale
        return max(0.5 if blk > 0 else 1.0, eff_base - blk) if avail_layers >= 0.99 else max(0.25, eff_base - blk * (avail_layers / sig_layers))

    nh = max(0, nx - 1) * ny
    nv = nx * max(0, ny - 1)
    cap_h = [0.0] * nh
    cap_v = [0.0] * nv
    for gy in range(ny):
        cy = y0 + (gy + 0.5) * cell
        for gx in range(nx - 1):
            a, b = gy * nx + gx, gy * nx + gx + 1
            if inside[a] and inside[b]:
                blk = 0.5 * (cell_block[a] + cell_block[b])
                cap_h[gy * (nx - 1) + gx] = _edge_cap(
                    x0 + (gx + 0.5) * cell, cy, x0 + (gx + 1.5) * cell, cy, blk,
                )
    for gy in range(ny - 1):
        cy0 = y0 + (gy + 0.5) * cell
        cy1 = y0 + (gy + 1.5) * cell
        for gx in range(nx):
            a, b = gy * nx + gx, (gy + 1) * nx + gx
            if inside[a] and inside[b]:
                cx = x0 + (gx + 0.5) * cell
                blk = 0.5 * (cell_block[a] + cell_block[b])
                cap_v[gy * nx + gx] = _edge_cap(cx, cy0, cx, cy1, blk)

    planes = _plane_nets(board)
    nc_by_name = {nc.name: nc for nc in board.netclasses}
    net_to_nc = {n.name: nc_by_name.get(n.netclass) for n in board.nets}
    nets_cells: list[list[tuple[int, int]]] = []
    for net, pts in sorted(metrics.net_points(board).items()):
        if net in planes or len(pts) < 2:
            continue
        cells = [(min(nx - 1, max(0, int((px - x0) // cell))),
                  min(ny - 1, max(0, int((py - y0) // cell)))) for px, py in pts]
        nc = net_to_nc.get(net)
        mult = 1
        if nc is not None and nc.track_width > 0:
            net_pitch = nc.track_width + max(0.0, nc.clearance)
            if net_pitch > 1.8 * pitch:
                mult = min(3, max(1, round(net_pitch / pitch)))
        for _ in range(mult):
            nets_cells.append(cells)

    raw = pf_fn(nx, ny, cap_h, cap_v, nets_cells, iterations=iterations)
    cell_ov: list[float] = raw["cell_overflow"]
    hotspots = []
    for gy in range(ny):
        for gx in range(nx):
            ov = cell_ov[gy * nx + gx]
            if ov > 1e-6:
                hotspots.append({
                    "gx": gx, "gy": gy,
                    "x_mm": round(x0 + (gx + 0.5) * cell, 3),
                    "y_mm": round(y0 + (gy + 0.5) * cell, 3),
                    "overflow": round(ov, 3),
                })
    hotspots.sort(key=lambda h: (-h["overflow"], h["gy"], h["gx"]))

    total_ov = float(raw["total_overflow"])
    unrouted_conns = int(raw.get("unrouted_connections", 0))
    energy = float(raw["congestion_energy"])
    wl_mm = float(raw["total_wirelength_cells"]) * cell
    routability_cost = round(total_ov * 10.0 + unrouted_conns * 25.0 + energy + 0.05 * wl_mm, 3)

    return {
        "available": True,
        "engine": "placer_core.pathfinder",
        "cell_mm": round(cell, 3),
        "grid": [nx, ny],
        "signal_layers": round(sig_layers, 2),
        "edge_capacity": round(base_cap, 3),
        "total_overflow": round(total_ov, 3),
        "max_overflow": round(float(raw["max_overflow"]), 3),
        "overflowed_edges": int(raw["overflowed_edges"]),
        "peak_utilization": round(float(raw["peak_utilization"]), 3),
        "congestion_energy": round(energy, 3),
        "total_wirelength_mm": round(wl_mm, 2),
        "routed_connections": int(raw["routed_connections"]),
        "unrouted_connections": unrouted_conns,
        "iterations_run": int(raw["iterations_run"]),
        "congestion_score": float(raw["congestion_score"]),
        "routability_cost": routability_cost,
        "hotspots": hotspots[:16],
        "_grid_meta": (x0, y0, cell, nx, ny, cell_ov),
    }


def public_summary(est: dict) -> dict:
    """Return a JSON-serializable view of ``estimate`` without internal grid metadata."""
    return {k: v for k, v in est.items() if not k.startswith("_")}


def summary(board: Board, *, iterations: int = 8) -> dict:
    """Run ``estimate`` and strip internal grid metadata for reports/evaluations."""
    return public_summary(estimate(board, iterations=iterations))


def part_inflations(board: Board, est: dict, fixed: set[str], *,
                    max_inflate_mm: float = 0.6, scale_mm: float = 0.2) -> dict[str, float]:
    """Compute per-movable-part courtyard inflation (mm) from PathFinder cell overflow."""
    meta = est.get("_grid_meta")
    if not est.get("available") or meta is None or est.get("total_overflow", 0.0) <= 1e-6:
        return {}
    x0, y0, cell, nx, ny, cell_ov = meta
    inflations: dict[str, float] = {}
    for fp in board.footprints:
        if fp.ref in fixed or fp.locked:
            continue
        bx0, by0, bx1, by1 = fp.box()
        gx0 = min(nx - 1, max(0, int((bx0 - x0) // cell)))
        gx1 = min(nx - 1, max(0, int((bx1 - x0) // cell)))
        gy0 = min(ny - 1, max(0, int((by0 - y0) // cell)))
        gy1 = min(ny - 1, max(0, int((by1 - y0) // cell)))
        peak = 0.0
        for gy in range(gy0, gy1 + 1):
            for gx in range(gx0, gx1 + 1):
                peak = max(peak, cell_ov[gy * nx + gx])
        if peak > 0.05:
            inflations[fp.ref] = round(min(max_inflate_mm, scale_mm * math.sqrt(peak)), 3)
    return inflations
