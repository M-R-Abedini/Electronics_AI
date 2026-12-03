# SPDX-License-Identifier: MIT
"""Deterministic quadrant dogbone escape for BGA packages on multi-layer boards (S6a).

Detects ball-grid arrays purely from SMD pad geometry (no hardcoded part or library
names), computes symmetric 4-quadrant diagonal dogbone via sites respecting board
minimum via/drill/track/clearance rules, and validates every segment and via against
all pads, drills, keepouts, obstacles, and previously locked S6a copper using a
spatial STRtree index.
"""

from __future__ import annotations

import math
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep
from shapely.strtree import STRtree

from ..eval.legality import board_polygon
from ..geometry import transform
from ..ir import Board, Footprint, Pad, plane_zone_layers
from .copper import (
    copper_separated,
    existing_holes,
    holes_separated,
    pad_layers,
    pad_polygon,
    via_layer_span,
)
from .fanout import _obstacle_hits_nets

BGA_MIN_PADS = 16
WLCSP_MIN_PADS = 9
BGA_MAX_PADS = 400
BGA_MIN_GRID = 4
WLCSP_MIN_GRID = 3
BGA_MIN_PITCH_MM = 0.35
BGA_MAX_PITCH_MM = 1.50
CLUSTER_TOL_MM = 0.08
MICROVIA_AUTO_PITCH_MM = 0.65
MICROVIA_MODES = ("auto", "on", "off")


def _is_real_net(net: str | None) -> bool:
    return bool(net) and not net.startswith("unconnected-(")


def _cluster_coords(values: list[float], tol: float = CLUSTER_TOL_MM) -> list[float]:
    if not values:
        return []
    ordered = sorted(values)
    groups: list[list[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def detect_bga(fp: Footprint) -> dict[str, Any] | None:
    """Detect a regular 2D SMD ball grid array (or fine-pitch WLCSP) from pad coordinates alone."""
    smd = [p for p in fp.pads if p.kind == "smd"]
    if len(smd) < WLCSP_MIN_PADS or len(smd) > BGA_MAX_PADS:
        return None
    areas = sorted(p.size[0] * p.size[1] for p in smd)
    med_area = areas[len(areas) // 2]
    # Exclude large exposed thermal pads so only ball pads define the array grid.
    balls = [p for p in smd if p.size[0] * p.size[1] <= max(med_area * 2.5, 0.01)]
    if len(balls) < WLCSP_MIN_PADS:
        return None
    # True BGA balls are symmetric (square/circular); reject elongated LGA/QFN perimeter modules.
    symmetric = sum(
        1 for p in balls
        if max(p.size[0], p.size[1]) > 0
        and abs(p.size[0] - p.size[1]) <= 0.12 * max(p.size[0], p.size[1])
    )
    if symmetric / len(balls) < 0.85:
        return None

    cols = _cluster_coords([p.local[0] for p in balls])
    rows = _cluster_coords([p.local[1] for p in balls])
    if len(cols) < WLCSP_MIN_GRID or len(rows) < WLCSP_MIN_GRID:
        return None

    dx_list = [cols[i + 1] - cols[i] for i in range(len(cols) - 1)]
    dy_list = [rows[i + 1] - rows[i] for i in range(len(rows) - 1)]
    px = _median(dx_list)
    py = _median(dy_list)
    if not (BGA_MIN_PITCH_MM <= px <= BGA_MAX_PITCH_MM and BGA_MIN_PITCH_MM <= py <= BGA_MAX_PITCH_MM):
        return None
    if abs(px - py) > 0.15 * max(px, py):
        return None
    fine_wlcsp = min(px, py) <= MICROVIA_AUTO_PITCH_MM
    if not fine_wlcsp and (len(balls) < BGA_MIN_PADS or len(cols) < BGA_MIN_GRID or len(rows) < BGA_MIN_GRID):
        return None

    # Regularity check: at least 75% of adjacent column/row steps match median pitch within 12%.
    good_x = sum(1 for d in dx_list if abs(d - px) <= 0.12 * px)
    good_y = sum(1 for d in dy_list if abs(d - py) <= 0.12 * py)
    if good_x / len(dx_list) < 0.75 or good_y / len(dy_list) < 0.75:
        return None

    # Confirm interior pads exist (distinguishes true 2D BGA/WLCSP from perimeter-only QFN/QFP).
    grid: dict[tuple[int, int], Pad] = {}
    for p in balls:
        ci = min(range(len(cols)), key=lambda i: abs(cols[i] - p.local[0]))
        ri = min(range(len(rows)), key=lambda i: abs(rows[i] - p.local[1]))
        if abs(cols[ci] - p.local[0]) <= CLUSTER_TOL_MM and abs(rows[ri] - p.local[1]) <= CLUSTER_TOL_MM:
            grid[(ci, ri)] = p
    ncols, nrows = len(cols), len(rows)
    interior = [k for k in grid if 0 < k[0] < ncols - 1 and 0 < k[1] < nrows - 1]
    min_interior = 1 if fine_wlcsp else 4
    if len(interior) < min_interior:
        return None

    pad_diam = _median([max(p.size[0], p.size[1]) for p in balls])
    return {
        "pitch_x": round(px, 6),
        "pitch_y": round(py, 6),
        "pad_diameter": round(pad_diam, 6),
        "cols": cols,
        "rows": rows,
        "ncols": ncols,
        "nrows": nrows,
        "grid": grid,
        "cx": 0.5 * (cols[0] + cols[-1]),
        "cy": 0.5 * (rows[0] + rows[-1]),
    }


def _quadrant_offsets(
    lx: float, ly: float, cx: float, cy: float, px: float, py: float
) -> list[tuple[float, float]]:
    """Return 4 diagonal dogbone midpoint offsets, primary outward quadrant first."""
    sx = -1.0 if lx < cx else 1.0
    sy = -1.0 if ly < cy else 1.0
    hx, hy = 0.5 * px, 0.5 * py
    return [
        (sx * hx, sy * hy),
        (sx * hx, -sy * hy),
        (-sx * hx, sy * hy),
        (-sx * hx, -sy * hy),
    ]


def _via_options(
    board: Board,
    net: str,
    pitch: float,
    pad_diam: float,
    *,
    dru_eff: dict[str, float] | None = None,
) -> list[tuple[float, float, float, float]]:
    """Return ordered legal (track_width, clearance, via_diameter, via_drill) tuples.

    Tries the netclass via first; if that via cannot clear neighboring balls at the
    dogbone midpoint, falls back to the board's minimum legal via diameter/drill
    (never below fab or ``.kicad_dru`` minimums).
    """
    eff = dru_eff or {}
    rules = board.netclass_of(net)
    min_w = float(board.rules.get("min_track_width") or 0.0)
    min_clr = float(board.rules.get("min_clearance") or 0.0)
    min_vd = max(float(board.rules.get("min_via_diameter") or 0.0), float(eff.get("min_via_diameter_mm") or 0.0))
    min_dr = max(float(board.rules.get("min_through_drill") or 0.0), float(eff.get("min_via_drill_mm") or 0.0))
    min_ann = max(float(board.rules.get("min_via_annular_width") or 0.0), float(eff.get("min_via_annular_width_mm") or 0.0))
    if min_dr > 0 and min_ann > 0:
        min_vd = max(min_vd, round(min_dr + 2.0 * min_ann, 4))

    nc_w = max(rules.track_width, min_w)
    nc_clr = max(rules.clearance, min_clr)
    nc_vd = max(rules.via_diameter, min_vd)
    nc_dr = max(rules.via_drill, min_dr)
    if nc_dr > 0 and min_ann > 0:
        nc_vd = max(nc_vd, round(nc_dr + 2.0 * min_ann, 4))

    diag_center_dist = 0.5 * math.hypot(pitch, pitch)
    # Between-via routing channel requirement: two adjacent dogbone vias spaced by `pitch`
    # must leave room for at least one signal track + 2*clearance to escape on inner layers.
    min_channel_nc = nc_w + 2.0 * nc_clr
    min_channel_fab = (min_w if min_w > 0 else nc_w) + 2.0 * nc_clr

    nc_fits_diag = diag_center_dist - 0.5 * pad_diam - 0.5 * nc_vd >= nc_clr + 0.005
    nc_leaves_channel = (pitch - nc_vd) >= min_channel_nc - 1e-4

    has_min_via = min_vd > 0 and min_dr > 0 and (abs(min_vd - nc_vd) > 1e-4 or abs(min_dr - nc_dr) > 1e-4)
    w_min = max(min_w, min(nc_w, max(min_w, 0.10))) if min_w > 0 else nc_w
    min_fits_diag = has_min_via and (diag_center_dist - 0.5 * pad_diam - 0.5 * min_vd >= nc_clr + 0.005)
    min_leaves_channel = has_min_via and ((pitch - min_vd) >= min_channel_fab - 1e-4)

    opts: list[tuple[float, float, float, float]] = []
    # Prefer the netclass via ONLY when it also leaves an open between-via escape channel;
    # otherwise prefer the legal board-minimum via first so inner routing channels stay open!
    if nc_fits_diag and nc_leaves_channel:
        opts.append((nc_w, nc_clr, nc_vd, nc_dr))
        if min_fits_diag:
            opts.append((w_min, nc_clr, min_vd, min_dr))
    elif min_fits_diag and min_leaves_channel:
        opts.append((w_min, nc_clr, min_vd, min_dr))
        if nc_fits_diag:
            opts.append((nc_w, nc_clr, nc_vd, nc_dr))
    else:
        if min_fits_diag:
            opts.append((w_min, nc_clr, min_vd, min_dr))
        if nc_fits_diag:
            opts.append((nc_w, nc_clr, nc_vd, nc_dr))
    return opts


def _microvia_spec(board: Board, net: str, pitch: float, pad_diam: float) -> tuple[float, float, float, float] | None:
    """Return legal (track_width, clearance, uvia_diameter, uvia_drill) for KiCad 10 microvia-in-pad.

    Respects board-wide microvia minimums, netclass microvia overrides, and board annular ring
    so generated L1-L2 / L2-L3 microvias pass KiCad 10 DRC with zero errors.
    """
    rules = board.netclass_of(net)
    min_w = float(board.rules.get("min_track_width") or 0.0)
    min_clr = float(board.rules.get("min_clearance") or 0.0)
    min_ud = float(board.rules.get("min_microvia_diameter") or 0.0)
    min_udr = float(board.rules.get("min_microvia_drill") or 0.0)
    min_ann = float(board.rules.get("min_via_annular_width") or 0.0)

    nc_w = max(rules.track_width, min_w) if min_w > 0 else rules.track_width
    w = max(min_w, min(nc_w, max(min_w, 0.12))) if min_w > 0 else nc_w
    clr = max(rules.clearance, min_clr)
    nc_ud = float(rules.microvia_diameter or 0.0)
    nc_udr = float(rules.microvia_drill or 0.0)

    drill = max(nc_udr, min_udr, 0.10)
    diam = max(nc_ud, min_ud, drill + 2.0 * min_ann, drill + 0.10)
    # Microvia-in-pad must clear neighboring balls on the pad layer (with small rounding margin).
    if pitch - 0.5 * (max(pad_diam, diam) + pad_diam) < clr - 0.005:
        return None
    return (round(w, 4), round(clr, 4), round(diam, 4), round(drill, 4))


def _adjacent_escape_layers(pad_layer: str, ordered_layers: list[str]) -> tuple[str | None, str | None]:
    """Return (adj1, adj2) inner escape layers stepping inward from ``pad_layer`` (F.Cu or B.Cu)."""
    if len(ordered_layers) < 4 or pad_layer not in (ordered_layers[0], ordered_layers[-1]):
        return (None, None)
    if pad_layer == ordered_layers[0]:
        adj1 = ordered_layers[1]
        adj2 = ordered_layers[2] if len(ordered_layers) >= 6 else None
        return (adj1, adj2)
    adj1 = ordered_layers[-2]
    adj2 = ordered_layers[-3] if len(ordered_layers) >= 6 else None
    return (adj1, adj2)


def _item_bbox(item: dict) -> tuple[float, float, float, float]:
    if "points" in item:
        pts = item["points"]
        hw = float(item.get("width") or 0.0) * 0.5
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs) - hw, min(ys) - hw, max(xs) + hw, max(ys) + hw)
    r = float(item.get("diameter") or 0.0) * 0.5
    x, y = float(item["x"]), float(item["y"])
    return (x - r, y - r, x + r, y + r)


def _bboxes_close(a: tuple[float, float, float, float], b: tuple[float, float, float, float], gap: float) -> bool:
    return not (a[2] + gap < b[0] or b[2] + gap < a[0] or a[3] + gap < b[1] or b[3] + gap < a[1])


def check_hdi_rule_conflicts(board: Board) -> list[dict[str, Any]]:
    """Detect geometric conflicts between board ``hole_clearance`` and fine-pitch BGA microvias.

    On a fine-pitch HDI BGA (e.g. 0.40 mm pitch, 0.22 mm pad, 0.10 mm microvia drill), the
    maximum geometrically possible drill-edge-to-adjacent-pad clearance is
    ``pitch - pad_diameter/2 - microvia_drill/2`` (0.240 mm). When a board retains KiCad's
    factory default ``hole_clearance = 0.25 mm``, every VIPPO microvia fails DRC.
    """
    rules = getattr(board, "rules", None)
    if not isinstance(rules, dict) or not rules.get("allow_microvias", False):
        return []
    hole_clr = float(rules.get("hole_clearance") or 0.0)
    if hole_clr <= 0.0:
        return []
    min_udr = float(rules.get("min_microvia_drill") or 0.0)
    netclasses = getattr(board, "netclasses", None) or []
    default_nc = next((c for c in netclasses if c.name == "Default"), netclasses[0] if netclasses else None)
    nc_udr = float(getattr(default_nc, "microvia_drill", 0.0) or 0.0)
    drill = max(nc_udr, min_udr, 0.10)

    conflicts: list[dict[str, Any]] = []
    for fp in sorted(getattr(board, "footprints", None) or [], key=lambda f: f.ref):
        bga = detect_bga(fp)
        if bga is None:
            continue
        pitch = min(bga["pitch_x"], bga["pitch_y"])
        if pitch > MICROVIA_AUTO_PITCH_MM:
            continue
        pad_diam = bga["pad_diameter"]
        max_possible = pitch - 0.5 * pad_diam - 0.5 * drill
        if hole_clr > max_possible - 1e-4:
            rec_clr = round(max(0.10, min(0.15, max_possible - 0.04)), 3)
            conflicts.append({
                "ref": fp.ref,
                "pitch_mm": round(pitch, 3),
                "pad_diameter_mm": round(pad_diam, 3),
                "microvia_drill_mm": round(drill, 3),
                "board_hole_clearance_mm": round(hole_clr, 3),
                "max_possible_hole_clearance_mm": round(max_possible, 4),
                "recommended_hole_clearance_mm": rec_clr,
                "message": (
                    f"Board hole_clearance ({hole_clr:.3f} mm) exceeds the maximum physically possible "
                    f"drill-to-adjacent-pad clearance ({max_possible:.3f} mm) for {pitch:.2f} mm pitch BGA "
                    f"{fp.ref} with {drill:.2f} mm microvias; lower hole_clearance to <= {rec_clr:.2f} mm "
                    "(or add a .kicad_dru microvia rule) before routing."
                ),
            })
    return conflicts


class _BgaContext:
    """Board-wide spatial index built once for fast, DRC-exact BGA escape validation."""

    def __init__(self, board: Board, fixed: list[dict], *, dru_eff: dict[str, float] | None = None) -> None:
        eff = dru_eff or {}
        self.board = board
        self.ordered_layers = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
        self.top_layer = self.ordered_layers[0]
        self.bottom_layer = self.ordered_layers[-1]
        self.outline = board_polygon(board)
        self.edge = max(float(board.rules.get("copper_edge_clearance") or 0.0), float(eff.get("edge_clearance_mm") or 0.0))
        self.hole_clearance = max(float(board.rules.get("hole_clearance") or 0.0), float(eff.get("hole_clearance_mm") or 0.0))
        self.hole_to_hole = max(float(board.rules.get("hole_to_hole") or 0.0), float(eff.get("hole_to_hole_mm") or 0.0))
        self.min_clr = float(board.rules.get("min_clearance") or 0.0)

        self.pad_geoms: list[Polygon] = []
        self.pad_meta: list[tuple[frozenset[str], str | None, str, float]] = []
        max_pad_clr = self.min_clr
        for fp in board.footprints:
            for pad in fp.pads:
                geom = pad_polygon(fp, pad, 0.0)
                lyrs = frozenset(pad_layers(fp, pad, self.ordered_layers))
                p_rules = board.netclass_of(pad.net) if pad.net else None
                p_clr = max(self.min_clr, p_rules.clearance) if p_rules else self.min_clr
                max_pad_clr = max(max_pad_clr, p_clr)
                self.pad_geoms.append(geom)
                self.pad_meta.append((lyrs, pad.net, pad.kind, p_clr))
        self.max_pad_clr = max_pad_clr
        self.pad_tree = STRtree(self.pad_geoms) if self.pad_geoms else None

        keepouts = [
            (area["layers"], area["keepout"], Polygon(area["polygons"][0], area["polygons"][1:]))
            for area in board.rule_areas
            if area.get("polygons")
        ]
        via_ko_polys = [g for _, flags, g in keepouts if flags.get("vias")]
        self.via_keepout = prep(unary_union(via_ko_polys)) if via_ko_polys else None
        self.track_keepout = {}
        for lyr in self.ordered_layers:
            polys = [g for lays, flags, g in keepouts if lyr in lays and flags.get("tracks")]
            self.track_keepout[lyr] = prep(unary_union(polys)) if polys else None

        # Precompute static un-netted board obstacles (mask_aperture, pad_keepout, copper_graphic).
        self.obstacles_raw: list[tuple[dict, str, Polygon, bool, float]] = []
        for item in board.obstacles:
            if item.get("net"):
                continue
            copper_lyr = item.get("copper", "")
            is_mask = item.get("kind") == "mask_aperture"
            grown = float(item.get("grown_mm") or 0.0)
            for ring in item.get("outlines", ()):
                if len(ring) >= 3:
                    self.obstacles_raw.append((item, copper_lyr, Polygon(ring), is_mask, grown))
        self.obs_tree = STRtree([o[2] for o in self.obstacles_raw]) if self.obstacles_raw else None

        self.holes: list[tuple[float, float, float, frozenset[str] | None]] = list(existing_holes(board, fixed))
        self.copper: list[tuple[dict, tuple[float, float, float, float], str, float]] = []
        self.vias_by_net: dict[str, list[dict]] = {}
        for item in fixed:
            self.register_copper(item, add_hole=False)

    def register_copper(self, item: dict, *, add_hole: bool = True) -> None:
        net = item.get("net") or ""
        rules = self.board.netclass_of(net) if net else None
        clr = max(self.min_clr, rules.clearance) if rules else self.min_clr
        if "points" not in item:
            span = sorted(via_layer_span(item, self.ordered_layers))
            stored = {**item, "layers": span}
            self.copper.append((stored, _item_bbox(item), net, clr))
            self.vias_by_net.setdefault(net, []).append(stored)
            if add_hole:
                self.holes.append((float(item["x"]), float(item["y"]), float(item["drill"]), frozenset(span)))
        else:
            self.copper.append((item, _item_bbox(item), net, clr))

    def _clears_obstacles(
        self,
        geom: Any,
        layers: str | set[str] | frozenset[str] | None,
        net: str,
        clr: float,
    ) -> bool:
        if self.obs_tree is None:
            return True
        layer_set = {layers} if isinstance(layers, str) else layers
        query_box = geom.buffer(clr + 0.05)
        for idx in self.obs_tree.query(query_box):
            item, obs_lyr, poly, is_mask, grown = self.obstacles_raw[int(idx)]
            if layer_set is not None and obs_lyr not in layer_set:
                continue
            if _obstacle_hits_nets(self.board, item, {net}):
                continue
            req = 0.0 if is_mask else max(0.0, clr - grown)
            if req <= 0.0:
                if geom.intersects(poly):
                    return False
            elif geom.distance(poly) < req - 1e-6:
                return False
        return True

    def _validate_microvia(
        self,
        net: str,
        via_xy: tuple[float, float],
        span_layers: tuple[str, str],
        clr: float,
        diameter: float,
        drill: float,
        *,
        allow_own_pad_at: tuple[float, float] | None = None,
        extra_copper: list[dict] | None = None,
        extra_holes: list[tuple[float, float, float, frozenset[str] | None]] | None = None,
    ) -> dict | None:
        if self.outline is None:
            return None
        vx, vy = round(via_xy[0], 4), round(via_xy[1], 4)
        via_pt = Point(vx, vy)
        via_disc = via_pt.buffer(diameter * 0.5)
        drill_disc = via_pt.buffer(drill * 0.5) if drill > 0.0 else via_pt
        if not self.outline.covers(via_disc.buffer(self.edge)):
            return None
        if self.via_keepout is not None and self.via_keepout.intersects(via_disc):
            return None
        span_set = frozenset(span_layers)
        if self.pad_tree is not None:
            pad_margin = 0.005
            search_pad_clr = max(clr, self.max_pad_clr, self.hole_clearance) + 0.02
            for idx in self.pad_tree.query(via_disc.buffer(search_pad_clr)):
                p_geom = self.pad_geoms[int(idx)]
                p_lyrs, p_net, p_kind, p_clr = self.pad_meta[int(idx)]
                if not (p_lyrs & span_set):
                    continue
                if allow_own_pad_at is not None and p_net == net and p_kind == "smd":
                    c = p_geom.centroid
                    if math.hypot(float(c.x) - allow_own_pad_at[0], float(c.y) - allow_own_pad_at[1]) <= 0.05:
                        continue
                if p_kind != "smd" and p_kind != "np_thru_hole" and p_net == net:
                    continue
                req = max(clr, p_clr) + pad_margin
                if via_disc.distance(p_geom) < req:
                    return None
                if self.hole_clearance > 0.0 and drill_disc.distance(p_geom) < self.hole_clearance + 0.002:
                    return None
        if not self._clears_obstacles(via_disc, span_set, net, clr):
            return None
        for other_via in self.vias_by_net.get(net, ()):
            if not (set(other_via.get("layers") or ()) & span_set):
                continue
            min_gap = (diameter + float(other_via["diameter"])) * 0.5 + clr
            if math.dist((vx, vy), (float(other_via["x"]), float(other_via["y"]))) < min_gap - 1e-6:
                return None
        via = {
            "x": vx,
            "y": vy,
            "diameter": diameter,
            "drill": drill,
            "net": net,
            "via_type": "micro",
            "layers": [span_layers[0], span_layers[1]],
            "filled": True,
            "capped": allow_own_pad_at is not None,
        }
        all_holes = self.holes + (extra_holes or [])
        if not holes_separated([via], all_holes, self.hole_to_hole, ordered_layers=self.ordered_layers):
            return None
        span_via = {**via, "layers": list(span_set)}
        v_box = _item_bbox(via)
        for item, i_box, i_net, i_clr in self.copper:
            if i_net == net:
                continue
            gap = max(clr, i_clr)
            if not _bboxes_close(v_box, i_box, gap):
                continue
            if not copper_separated([], [span_via], [item], gap):
                return None
        if extra_copper:
            for item in extra_copper:
                if item.get("net") == net:
                    continue
                if not copper_separated([], [span_via], [item], clr):
                    return None
        return via

    def validate_escape_stub(
        self,
        net: str,
        layer: str,
        pts: list[tuple[float, float]],
        width: float,
        clr: float,
    ) -> list[dict] | None:
        """Validate a multi-segment surface escape stub against outline, keepouts, pads, holes, and copper."""
        if len(pts) < 2 or self.outline is None:
            return None
        rpts = [(round(p[0], 4), round(p[1], 4)) for p in pts]
        clean: list[tuple[float, float]] = [rpts[0]]
        for p in rpts[1:]:
            if math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1e-4:
                clean.append(p)
        if len(clean) < 2:
            return None
        line = LineString(clean)
        track_copper = line.buffer(width * 0.5)
        if not self.outline.covers(track_copper.buffer(self.edge)):
            return None
        tko = self.track_keepout.get(layer)
        if tko is not None and tko.intersects(track_copper):
            return None
        if self.pad_tree is not None:
            search_pad_clr = max(clr, self.max_pad_clr) + 0.02
            for idx in self.pad_tree.query(track_copper.buffer(search_pad_clr)):
                p_geom = self.pad_geoms[int(idx)]
                p_lyrs, p_net, p_kind, p_clr = self.pad_meta[int(idx)]
                if layer not in p_lyrs:
                    continue
                if p_net == net and p_kind != "np_thru_hole":
                    continue
                if track_copper.distance(p_geom) < max(clr, p_clr) + 0.004:
                    return None
        if self.hole_clearance > 0.0:
            for hx, hy, hd, h_span in self.holes:
                if h_span is not None and layer not in h_span:
                    continue
                if line.distance(Point(hx, hy)) < 0.5 * width + 0.5 * hd + self.hole_clearance + 0.004:
                    return None
        if not self._clears_obstacles(track_copper, layer, net, clr):
            return None
        segs = [
            {"layer": layer, "width": width, "net": net, "points": [clean[k], clean[k + 1]]}
            for k in range(len(clean) - 1)
        ]
        for seg in segs:
            s_box = _item_bbox(seg)
            for item, i_box, i_net, i_clr in self.copper:
                if i_net == net:
                    continue
                gap = max(clr, i_clr) + 0.003
                if not _bboxes_close(s_box, i_box, gap):
                    continue
                if not copper_separated([seg], [], [item], gap):
                    return None
        return segs

    def validate_through_via_at(
        self,
        net: str,
        via_xy: tuple[float, float],
        clr: float,
        diameter: float,
        drill: float,
    ) -> dict | None:
        """Validate a through-hole via site at ``via_xy`` against all board rules and copper."""
        if self.outline is None:
            return None
        vx, vy = round(via_xy[0], 4), round(via_xy[1], 4)
        via_pt = Point(vx, vy)
        via_disc = via_pt.buffer(diameter * 0.5)
        drill_disc = via_pt.buffer(drill * 0.5) if drill > 0.0 else via_pt
        if not self.outline.covers(via_disc.buffer(self.edge)):
            return None
        if self.via_keepout is not None and self.via_keepout.intersects(via_disc):
            return None
        if self.pad_tree is not None:
            search_pad_clr = max(clr, self.max_pad_clr, self.hole_clearance) + 0.02
            for idx in self.pad_tree.query(via_disc.buffer(search_pad_clr)):
                p_geom = self.pad_geoms[int(idx)]
                _p_lyrs, p_net, p_kind, p_clr = self.pad_meta[int(idx)]
                if p_kind != "smd" and p_kind != "np_thru_hole" and p_net == net:
                    continue
                if via_disc.distance(p_geom) < max(clr, p_clr) + 0.005:
                    return None
                if self.hole_clearance > 0.0 and drill_disc.distance(p_geom) < self.hole_clearance + 0.004:
                    return None
        if not self._clears_obstacles(via_disc, None, net, clr):
            return None
        via = {
            "x": vx,
            "y": vy,
            "diameter": diameter,
            "drill": drill,
            "net": net,
            "via_type": "through",
            "layers": [self.top_layer, self.bottom_layer],
        }
        if not holes_separated([via], self.holes, self.hole_to_hole, ordered_layers=self.ordered_layers):
            return None
        v_box = _item_bbox(via)
        for item, i_box, i_net, i_clr in self.copper:
            if i_net == net:
                continue
            gap = max(clr, i_clr) + 0.003
            if not _bboxes_close(v_box, i_box, gap):
                continue
            if not copper_separated([], [via], [item], gap):
                return None
        return via

    def validate_staggered_microvia(
        self,
        net: str,
        pad_layer: str,
        adj1_layer: str,
        adj2_layer: str,
        pad_xy: tuple[float, float],
        stagger_xy: tuple[float, float],
        width: float,
        clr: float,
        diameter: float,
        drill: float,
    ) -> list[dict] | None:
        """Validate VIPPO L1-L2 at pad center + short adj1 track + staggered L2-L3 microvia."""
        v1 = self._validate_microvia(
            net, pad_xy, (pad_layer, adj1_layer), clr, diameter, drill,
            allow_own_pad_at=pad_xy,
        )
        if v1 is None:
            return None
        vx1, vy1 = v1["x"], v1["y"]
        vx2, vy2 = round(stagger_xy[0], 4), round(stagger_xy[1], 4)
        # Strictly staggered (non-stacked): ensure laser drills on L1-L2 and L2-L3 stay cleanly separated.
        min_stagger = max(diameter + clr, drill + self.hole_to_hole)
        if math.hypot(vx2 - vx1, vy2 - vy1) < min_stagger - 1e-4:
            return None
        seg_pts = [(vx1, vy1), (vx2, vy2)]
        line = LineString(seg_pts)
        track_copper = line.buffer(width * 0.5)
        if self.outline is None or not self.outline.covers(track_copper.buffer(self.edge)):
            return None
        tko = self.track_keepout.get(adj1_layer)
        if tko is not None and tko.intersects(track_copper):
            return None
        if self.pad_tree is not None:
            search_pad_clr = max(clr, self.max_pad_clr) + 0.02
            for idx in self.pad_tree.query(track_copper.buffer(search_pad_clr)):
                p_geom = self.pad_geoms[int(idx)]
                p_lyrs, p_net, p_kind, p_clr = self.pad_meta[int(idx)]
                if adj1_layer not in p_lyrs:
                    continue
                if p_net == net and p_kind != "np_thru_hole":
                    continue
                if track_copper.distance(p_geom) < max(clr, p_clr) + 0.005:
                    return None
        if not self._clears_obstacles(track_copper, adj1_layer, net, clr):
            return None
        track = {"layer": adj1_layer, "width": width, "net": net, "points": seg_pts}
        t_box = _item_bbox(track)
        for item, i_box, i_net, i_clr in self.copper:
            if i_net == net:
                continue
            gap = max(clr, i_clr)
            if not _bboxes_close(t_box, i_box, gap):
                continue
            if not copper_separated([track], [], [item], gap):
                return None
        v1_hole = (vx1, vy1, drill, frozenset((pad_layer, adj1_layer)))
        v2 = self._validate_microvia(
            net, (vx2, vy2), (adj1_layer, adj2_layer), clr, diameter, drill,
            extra_holes=[v1_hole],
        )
        if v2 is None:
            return None
        return [v1, track, v2]

    def validate_dogbone(
        self,
        net: str,
        pad_layer: str,
        pad_xy: tuple[float, float],
        via_xy: tuple[float, float],
        width: float,
        clr: float,
        diameter: float,
        drill: float,
    ) -> tuple[dict, dict] | None:
        if self.outline is None:
            return None
        vx, vy = round(via_xy[0], 4), round(via_xy[1], 4)
        via_pt = Point(vx, vy)
        via_disc = via_pt.buffer(diameter * 0.5)
        if not self.outline.covers(via_disc.buffer(self.edge)):
            return None
        if self.via_keepout is not None and self.via_keepout.intersects(via_disc):
            return None

        seg_pts = [(pad_xy[0], pad_xy[1]), (vx, vy)]
        line = LineString(seg_pts)
        if line.length < 1e-4:
            return None
        track_copper = line.buffer(width * 0.5)
        if not self.outline.covers(track_copper.buffer(self.edge)):
            return None
        tko = self.track_keepout.get(pad_layer)
        if tko is not None and tko.intersects(track_copper):
            return None

        # Check pads via STRtree (only neighboring balls are inspected).
        drill_disc = via_pt.buffer(drill * 0.5) if drill > 0.0 else via_pt
        if self.pad_tree is not None:
            pad_margin = 0.005  # small safety margin for Specctra DSN integer-grid rounding
            search_pad_clr = max(clr, self.max_pad_clr, self.hole_clearance) + 0.02
            for idx in self.pad_tree.query(via_disc.buffer(search_pad_clr)):
                p_geom = self.pad_geoms[int(idx)]
                _lyrs, p_net, p_kind, p_clr = self.pad_meta[int(idx)]
                # Via must clear ALL SMD pads (including same-net SMD pads) and all non-same-net/NPTH pads.
                if p_kind != "smd" and p_kind != "np_thru_hole" and p_net == net:
                    continue
                req = max(clr, p_clr) + pad_margin
                if via_disc.distance(p_geom) < req:
                    return None
                if self.hole_clearance > 0.0 and drill_disc.distance(p_geom) < self.hole_clearance + 0.002:
                    return None
            for idx in self.pad_tree.query(track_copper.buffer(search_pad_clr)):
                p_geom = self.pad_geoms[int(idx)]
                p_lyrs, p_net, p_kind, p_clr = self.pad_meta[int(idx)]
                if pad_layer not in p_lyrs:
                    continue
                if p_net == net and p_kind != "np_thru_hole":
                    continue
                req = max(clr, p_clr) + pad_margin
                if track_copper.distance(p_geom) < req:
                    return None

        if not self._clears_obstacles(via_disc, None, net, clr):
            return None
        if not self._clears_obstacles(track_copper, pad_layer, net, clr):
            return None

        # Same-net via separation (avoid overlapping or crowding another escape via on the same net).
        for other_via in self.vias_by_net.get(net, ()):
            min_gap = (diameter + float(other_via["diameter"])) * 0.5 + clr
            if math.dist((vx, vy), (float(other_via["x"]), float(other_via["y"]))) < min_gap - 1e-6:
                return None

        via = {
            "x": vx,
            "y": vy,
            "diameter": diameter,
            "drill": drill,
            "net": net,
            "layers": [self.top_layer, self.bottom_layer],
        }
        if not holes_separated([via], self.holes, self.hole_to_hole, ordered_layers=self.ordered_layers):
            return None

        track = {"layer": pad_layer, "width": width, "net": net, "points": seg_pts}
        span_via = {**via, "layers": self.ordered_layers}
        v_box = _item_bbox(via)
        t_box = _item_bbox(track)
        for item, i_box, i_net, i_clr in self.copper:
            if i_net == net:
                continue
            gap = max(clr, i_clr)
            if not (_bboxes_close(v_box, i_box, gap) or _bboxes_close(t_box, i_box, gap)):
                continue
            if not copper_separated([track], [span_via], [item], gap):
                return None
        return track, via


def plan_bga_escapes(
    board: Board,
    intent: dict,
    *,
    fixed: list[dict],
    already_handled: set[tuple[str, str]] | None = None,
    include_signals: bool = True,
    microvia: str = "auto",
    dru_eff: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Generate DRC-safe BGA escapes (quadrant dogbone + HDI microvia-in-pad) on >= 4-layer boards.

    ``microvia`` policy:
      - ``"off"``: classic quadrant dogbone through-vias only.
      - ``"auto"`` (default): activates IPC-4761 Type VII Microvia-in-Pad (L1-L2 VIPPO and
        staggered L2-L3 on >= 6-layer boards) ONLY when ``board.rules['allow_microvias']`` is
        True and either pitch <= 0.65 mm or dogbone cannot fit a legal channel-preserving via.
      - ``"on"``: prefers Microvia-in-Pad whenever ``board.rules['allow_microvias']`` is True
        on >= 4-layer boards, falling back to dogbone if needed.
    """
    if microvia not in MICROVIA_MODES:
        raise ValueError(f"unsupported microvia mode {microvia!r}; expected one of {MICROVIA_MODES}")
    handled = set(already_handled or ())
    if len(board.copper_layers) < 4:
        return {"copper": [], "rows": [], "packages": []}

    by_canon = {cl.name: cl.canonical for cl in board.copper_layers}
    planes = plane_zone_layers(board)
    plane_polys: dict[str, Any] = {}
    plane_layers_by_net: dict[str, set[str]] = {}
    for z in board.zones:
        if z.get("net") and z.get("outline") and z.get("uuid") in planes:
            poly = Polygon(z["outline"][0], z["outline"][1:])
            if not poly.is_empty:
                prev = plane_polys.get(z["net"])
                plane_polys[z["net"]] = poly if prev is None else unary_union([prev, poly])
            canon_lyrs = {by_canon.get(n, n) for n in planes[z["uuid"]]}
            plane_layers_by_net.setdefault(z["net"], set()).update(canon_lyrs)
    plane_nets = set(plane_polys)
    board_allows_uvia = bool(board.rules.get("allow_microvias", False))

    bgas: list[tuple[Footprint, dict[str, Any]]] = []
    for fp in sorted(board.footprints, key=lambda f: f.ref):
        bga = detect_bga(fp)
        if bga is not None:
            bgas.append((fp, bga))
    if not bgas:
        return {"copper": [], "rows": [], "packages": []}

    ctx = _BgaContext(board, fixed, dru_eff=dru_eff)
    new_copper: list[dict] = []
    rows: list[dict[str, Any]] = []
    packages: list[dict[str, Any]] = []

    for fp, bga in bgas:
        px, py = bga["pitch_x"], bga["pitch_y"]
        pitch = min(px, py)
        pad_diam = bga["pad_diameter"]
        ncols, nrows = bga["ncols"], bga["nrows"]
        cx, cy = bga["cx"], bga["cy"]

        # On fine-pitch HDI BGAs (pitch <= 0.65 mm with allow_microvias=True), inner-ring
        # (ring >= 1) signal balls physically cannot escape on the surface layer and require
        # microvia-in-pad escape automatically.
        auto_hdi_signals = (
            microvia != "off"
            and board_allows_uvia
            and (microvia == "on" or pitch <= MICROVIA_AUTO_PITCH_MM)
        )
        escape_sig_here = bool(include_signals or auto_hdi_signals)

        # Sort balls from outermost inner ring inward for deterministic, symmetric fanout.
        candidates: list[tuple[int, int, int, Pad]] = []
        for (ci, ri), pad in bga["grid"].items():
            if not _is_real_net(pad.net):
                continue
            if (fp.ref, str(pad.number)) in handled:
                continue
            is_plane = pad.net in plane_nets
            if not escape_sig_here and not is_plane:
                continue
            ring = min(ci, ncols - 1 - ci, ri, nrows - 1 - ri)
            is_outer = ring == 0
            if is_outer and not is_plane:
                # Outer-perimeter signal balls escape on the surface layer without needing a via.
                continue
            candidates.append((ring, ri, ci, pad))
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))

        pkg_planned = len(candidates)
        pkg_routed = 0
        pkg_microvia = 0
        for ring, _ri, _ci, pad in candidates:
            net = pad.net
            pad_lyrs = pad_layers(fp, pad, ctx.ordered_layers)
            if len(pad_lyrs) != 1:
                continue
            pad_layer = pad_lyrs[0]
            pad_xy = fp.pad_world(pad)
            offsets = _quadrant_offsets(pad.local[0], pad.local[1], cx, cy, px, py)
            opts = _via_options(board, net, pitch, pad_diam, dru_eff=dru_eff)
            row: dict[str, Any] = {"ref": fp.ref, "pad": str(pad.number), "net": net, "routed": False}

            adj1, adj2 = _adjacent_escape_layers(pad_layer, ctx.ordered_layers)
            plane_adj2 = (
                ctx.ordered_layers[2] if (pad_layer == ctx.ordered_layers[0] and len(ctx.ordered_layers) >= 4)
                else (ctx.ordered_layers[-3] if (pad_layer == ctx.ordered_layers[-1] and len(ctx.ordered_layers) >= 4) else None)
            )
            all_plane_lyrs = set().union(*plane_layers_by_net.values()) if plane_layers_by_net else set()
            want_uvia = (
                microvia != "off"
                and board_allows_uvia
                and adj1 is not None
                and (microvia == "on" or pitch <= MICROVIA_AUTO_PITCH_MM or not opts)
            )
            target_plane = plane_polys.get(net) if (not escape_sig_here) else None
            net_plane_lyrs = plane_layers_by_net.get(net, set())

            placed_uvia: list[dict] | None = None
            uvia_kind: str | None = None
            if want_uvia:
                uspec = _microvia_spec(board, net, pitch, pad_diam)
                if uspec is not None:
                    uw, uclr, ud, udr = uspec
                    stagger_layer = (
                        plane_adj2
                        if (net in plane_nets and adj1 not in net_plane_lyrs and plane_adj2 is not None and plane_adj2 in net_plane_lyrs)
                        else (
                            adj2
                            if (adj2 is not None and escape_sig_here and net not in plane_nets
                                and (ring >= 2 or adj1 in all_plane_lyrs))
                            else None
                        )
                    )
                    need_l2_l3 = stagger_layer is not None
                    can_l1_l2 = (
                        (net not in plane_nets and adj1 not in all_plane_lyrs)
                        or (adj1 in net_plane_lyrs)
                        or (ring >= 1 and adj1 not in all_plane_lyrs)
                    )
                    if need_l2_l3 and stagger_layer is not None:
                        # Do not draw a foreign-net staggered stub inside a solid plane layer adj1.
                        if net in plane_nets or adj1 not in all_plane_lyrs:
                            for dx, dy in offsets:
                                stag_xy = transform((pad.local[0] + dx, pad.local[1] + dy), (fp.x, fp.y), fp.rotation)
                                if target_plane is not None and not target_plane.covers(Point(round(stag_xy[0], 4), round(stag_xy[1], 4))):
                                    continue
                                got_u = ctx.validate_staggered_microvia(
                                    net, pad_layer, adj1, stagger_layer, pad_xy, stag_xy, uw, uclr, ud, udr,
                                )
                                if got_u is not None:
                                    placed_uvia = got_u
                                    uvia_kind = "microvia_l1_l2_l3_staggered"
                                    break
                        # If tight pitch (e.g. 0.40 mm WLCSP) cannot fit a staggered L2-L3 microvia,
                        # or adj1 is a solid plane layer for a signal ball, use an IPC-4761 stacked
                        # L1-L2 + L2-L3 microvia-in-pad straight through adj1 to stagger_layer.
                        if placed_uvia is None and (net in plane_nets or adj1 in all_plane_lyrs) and (
                            target_plane is None or target_plane.covers(Point(round(pad_xy[0], 4), round(pad_xy[1], 4)))
                        ):
                            v1 = ctx._validate_microvia(
                                net, pad_xy, (pad_layer, adj1), uclr, ud, udr,
                                allow_own_pad_at=pad_xy,
                            )
                            if v1 is not None:
                                v2 = ctx._validate_microvia(
                                    net, pad_xy, (adj1, stagger_layer), uclr, ud, udr,
                                    allow_own_pad_at=None,
                                )
                                if v2 is not None:
                                    placed_uvia = [v1, v2]
                                    uvia_kind = "microvia_l1_l2_l3_stacked"
                    if placed_uvia is None and can_l1_l2 and (target_plane is None or target_plane.covers(Point(round(pad_xy[0], 4), round(pad_xy[1], 4)))):
                        v1 = ctx._validate_microvia(
                            net, pad_xy, (pad_layer, adj1), uclr, ud, udr,
                            allow_own_pad_at=pad_xy,
                        )
                        if v1 is not None:
                            placed_uvia = [v1]
                            uvia_kind = "microvia_in_pad_l1_l2"
                    # Deeper inner power/ground plane (e.g. In4.Cu 1V8 on an 8L HDI board):
                    # when a board-legal VIPPO through-via fits inside the BGA ball pad, drop straight to it.
                    if (
                        placed_uvia is None
                        and net in plane_nets
                        and net_plane_lyrs
                        and not (net_plane_lyrs & {adj1, plane_adj2})
                        and (target_plane is None or target_plane.covers(Point(round(pad_xy[0], 4), round(pad_xy[1], 4))))
                    ):
                        nc_t = board.netclass_of(net)
                        tvd = max(
                            float(getattr(nc_t, "via_diameter", 0.0) or 0.0) if nc_t else 0.0,
                            float(board.rules.get("min_via_diameter") or 0.0),
                        )
                        tvdr = max(
                            float(getattr(nc_t, "via_drill", 0.0) or 0.0) if nc_t else 0.0,
                            float(board.rules.get("min_through_drill") or 0.0),
                        )
                        min_ann = float(board.rules.get("min_via_annular_width") or 0.0)
                        if 0.5 * (tvd - tvdr) + 1e-6 < min_ann:
                            tvd = round(tvdr + 2.0 * min_ann, 4)
                        if tvd > 0.0 and tvdr > 0.0 and tvd <= pad_diam + 0.06:
                            vt = ctx._validate_microvia(
                                net, pad_xy, tuple(ctx.ordered_layers), uclr, tvd, tvdr,
                                allow_own_pad_at=pad_xy,
                            )
                            if vt is not None:
                                vt["layers"] = [ctx.top_layer, ctx.bottom_layer]
                                vt["via_type"] = "through"
                                vt["filled"] = True
                                vt["capped"] = True
                                placed_uvia = [vt]
                                uvia_kind = "vippo_through_plane"

            if placed_uvia is not None:
                for item in placed_uvia:
                    ctx.register_copper(item, add_hole=("points" not in item))
                new_copper.extend(placed_uvia)
                handled.add((fp.ref, str(pad.number)))
                pkg_routed += 1
                pkg_microvia += 1
                vias_u = [c for c in placed_uvia if "points" not in c]
                tracks_u = [c for c in placed_uvia if "points" in c]
                row.update(
                    routed=True,
                    kind=uvia_kind,
                    via_type=vias_u[0].get("via_type", "micro"),
                    via_count=len(vias_u),
                    via_diameter_mm=vias_u[0]["diameter"],
                    via_drill_mm=vias_u[0]["drill"],
                    layers=[v["layers"] for v in vias_u],
                    length_mm=round(sum(math.dist(t["points"][0], t["points"][1]) for t in tracks_u), 3),
                )
                rows.append(row)
                continue

            if not opts:
                row["failed"] = "pitch_requires_microvia_or_vip"
                rows.append(row)
                continue

            placed_pair: tuple[dict, dict] | None = None
            for width, clr, vd, vdr in opts:
                for dx, dy in offsets:
                    via_xy = transform((pad.local[0] + dx, pad.local[1] + dy), (fp.x, fp.y), fp.rotation)
                    if target_plane is not None and not target_plane.covers(Point(round(via_xy[0], 4), round(via_xy[1], 4))):
                        continue
                    got = ctx.validate_dogbone(net, pad_layer, pad_xy, via_xy, width, clr, vd, vdr)
                    if got is not None:
                        placed_pair = got
                        break
                if placed_pair is not None:
                    break

            if placed_pair is not None:
                track, via = placed_pair
                ctx.register_copper(track, add_hole=False)
                ctx.register_copper(via, add_hole=True)
                new_copper.extend([track, via])
                handled.add((fp.ref, str(pad.number)))
                pkg_routed += 1
                row.update(
                    routed=True,
                    kind="dogbone_through",
                    via_type="through",
                    via_diameter_mm=via["diameter"],
                    via_drill_mm=via["drill"],
                    length_mm=round(math.dist(track["points"][0], track["points"][1]), 3),
                )
            else:
                row["failed"] = "via_site_blocked"
            rows.append(row)

        packages.append({
            "ref": fp.ref,
            "balls": len(bga["grid"]),
            "pitch_mm": round(pitch, 3),
            "planned": pkg_planned,
            "routed": pkg_routed,
            "microvia_routed": pkg_microvia,
        })

    return {"copper": new_copper, "rows": rows, "packages": packages, "hdi_rule_conflicts": check_hdi_rule_conflicts(board)}


FINE_PERIM_MIN_PADS = 8
FINE_PERIM_MIN_PITCH_MM = 0.30
FINE_PERIM_MAX_PITCH_MM = 0.55


def detect_fine_pitch_perimeter(fp: Footprint) -> dict[str, Any] | None:
    """Detect fine-pitch perimeter SMD packages (QFN/QFP/DFN, 0.30-0.55 mm pitch) from pad geometry."""
    smd = [p for p in fp.pads if p.kind == "smd"]
    if len(smd) < FINE_PERIM_MIN_PADS or detect_bga(fp) is not None:
        return None
    areas = sorted(p.size[0] * p.size[1] for p in smd)
    med_area = areas[len(areas) // 2]
    perim = [p for p in smd if p.size[0] * p.size[1] <= max(med_area * 2.5, 0.01)]
    if len(perim) < FINE_PERIM_MIN_PADS:
        return None

    xmin = min(p.local[0] for p in perim)
    xmax = max(p.local[0] for p in perim)
    ymin = min(p.local[1] for p in perim)
    ymax = max(p.local[1] for p in perim)
    if (xmax - xmin) < 1.5 and (ymax - ymin) < 1.5:
        return None

    edge_tol = 0.22
    edge_buckets: dict[str, list[Pad]] = {"left": [], "right": [], "top": [], "bottom": []}
    for p in perim:
        dists = [
            (abs(p.local[0] - xmin), "left"),
            (abs(p.local[0] - xmax), "right"),
            (abs(p.local[1] - ymin), "top"),
            (abs(p.local[1] - ymax), "bottom"),
        ]
        d_min, side_name = min(dists, key=lambda item: item[0])
        if d_min <= edge_tol:
            edge_buckets[side_name].append(p)

    normals = {
        "left": ((-1.0, 0.0), (0.0, 1.0)),
        "right": ((1.0, 0.0), (0.0, 1.0)),
        "top": ((0.0, -1.0), (1.0, 0.0)),
        "bottom": ((0.0, 1.0), (1.0, 0.0)),
    }
    edges: list[dict[str, Any]] = []
    min_pitch = math.inf
    for ename in ("left", "right", "top", "bottom"):
        epads = edge_buckets[ename]
        if len(epads) < 4:
            continue
        out_n, tan_v = normals[ename]
        epads.sort(key=lambda p, tv=tan_v: p.local[0] * tv[0] + p.local[1] * tv[1])
        coords = [p.local[0] * tan_v[0] + p.local[1] * tan_v[1] for p in epads]
        steps = [coords[k + 1] - coords[k] for k in range(len(coords) - 1) if (coords[k + 1] - coords[k]) > 0.10]
        if not steps:
            continue
        pitch = _median(steps)
        if not (FINE_PERIM_MIN_PITCH_MM <= pitch <= FINE_PERIM_MAX_PITCH_MM):
            continue
        pad_w = _median([min(p.size[0], p.size[1]) for p in epads])
        pad_l = _median([max(p.size[0], p.size[1]) for p in epads])
        edges.append({
            "name": ename,
            "pads": epads,
            "out_local": out_n,
            "tan_local": tan_v,
            "pitch_mm": round(pitch, 4),
            "pad_width_mm": round(pad_w, 4),
            "pad_length_mm": round(pad_l, 4),
        })
        min_pitch = min(min_pitch, pitch)

    if not edges:
        return None
    return {
        "ref": fp.ref,
        "min_pitch_mm": round(min_pitch, 4),
        "edges": edges,
        "pad_count": sum(len(e["pads"]) for e in edges),
    }


def plan_fine_pitch_perimeter_escapes(
    board: Board,
    intent: dict | None,
    *,
    fixed: list[dict],
    already_handled: set[tuple[str, str]] | None = None,
    dru_eff: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Plan DRC-checked radial 45-deg fanout escape stubs for fine-pitch perimeter QFN/QFP packages.

    Activates only on edges where adjacent pad pitch creates a pad-exit clearance pinch against the
    netclass width/clearance (e.g. 0.40 mm QFN-56 with 0.20 mm Default clearance). Emits short
    necked stubs fanning out to >= 0.62 mm tip spacing so Freerouting attaches cleanly without
    pad-exit deadlocks, and drops plane-tap vias at stub tips for inner-plane power/GND pins.
    """
    ordered = [cl.canonical for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    if len(ordered) < 2:
        return {"copper": [], "rows": [], "packages": [], "taps": []}

    eff = dru_eff or {}
    board_min_w = max(float(board.rules.get("min_track_width") or 0.0), float(eff.get("min_track_width_mm") or 0.0))
    board_min_clr = max(float(board.rules.get("min_clearance") or 0.0), float(eff.get("min_clearance_mm") or 0.0))
    min_legal_w = board_min_w if board_min_w > 0.0 else 0.127

    planes = plane_zone_layers(board)
    by_canon = {cl.name: cl.canonical for cl in board.copper_layers}
    outer_lyrs = {ordered[0], ordered[-1]}
    pours: dict[str, set[str]] = {}
    plane_polys_by_net: dict[str, Any] = {}
    for z in board.zones:
        znet = z.get("net")
        if not znet or not z.get("outline") or z.get("uuid") not in planes:
            continue
        z_lyrs = {by_canon.get(n, n) for n in planes[z["uuid"]]} - outer_lyrs
        if z_lyrs:
            pours.setdefault(znet, set()).update(z_lyrs)
            poly = Polygon(z["outline"][0], z["outline"][1:])
            if znet in plane_polys_by_net:
                plane_polys_by_net[znet] = plane_polys_by_net[znet].union(poly)
            else:
                plane_polys_by_net[znet] = poly

    ctx = _BgaContext(board, fixed, dru_eff=dru_eff)
    handled = set(already_handled or ())
    new_copper: list[dict] = []
    rows: list[dict] = []
    packages: list[dict] = []
    tap_items: list[tuple[dict, dict | None, dict]] = []

    for fp in sorted(board.footprints, key=lambda f: f.ref):
        det = detect_fine_pitch_perimeter(fp)
        if det is None:
            continue
        pkg_planned = 0
        pkg_routed = 0
        for edge in det["edges"]:
            epads: list[Pad] = edge["pads"]
            pitch = float(edge["pitch_mm"])
            pad_w = float(edge["pad_width_mm"])
            pad_l = float(edge["pad_length_mm"])
            ux, uy = edge["out_local"]
            tx, ty = edge["tan_local"]
            pad_gap = max(0.0, pitch - pad_w)
            m = len(epads)
            mid = 0.5 * (m - 1)

            # Process outer pins first (rank 0, 1, ...) so outer 45-deg fanout legs nest cleanly.
            pad_order = sorted(range(m), key=lambda k: (min(k, m - 1 - k), k))
            for k in pad_order:
                pad = epads[k]
                net = pad.net
                if not _is_real_net(net) or (fp.ref, str(pad.number)) in handled:
                    continue
                lyrs = pad_layers(fp, pad, ordered)
                if not lyrs:
                    continue
                pad_layer = lyrs[0]
                nc = board.netclass_of(net)
                nc_w = float(nc.track_width) if nc else 0.20
                nc_clr = max(board_min_clr, float(nc.clearance) if nc else 0.15)
                # Activate only when this edge is pinched against the netclass width/clearance.
                if not (pad_gap <= nc_clr + 0.03 or pad_w < nc_w - 0.01 or pitch <= 0.45):
                    continue
                pkg_planned += 1
                row: dict[str, Any] = {
                    "ref": fp.ref,
                    "pad": str(pad.number),
                    "net": net,
                    "routed": False,
                    "kind": "qfn_perimeter_stub",
                }

                max_clear_w = max(min_legal_w, pitch - nc_clr - 0.045)
                stub_w = round(max(min_legal_w, min(nc_w, pad_w * 0.85, max_clear_w)), 3)
                # Ensure stub width does not exceed board min clearance budget against neighbors.
                if stub_w > nc_w:
                    stub_w = round(nc_w, 3)

                target_tip_pitch = max(0.62, nc_w + nc_clr + 0.22)
                d_idx = k - mid
                rank = min(k, m - 1 - k)
                lat = d_idx * max(0.0, target_tip_pitch - pitch)
                step_out = max(0.20, (stub_w + nc_clr + 0.03) * math.sqrt(2.0) - pitch)
                lx, ly = pad.local
                base_out = 0.5 * pad_l + 0.25

                candidates_local: list[list[tuple[float, float]]] = []
                # Candidate 1: Full pyramid 45-deg radial fanout
                exit1 = (lx + ux * (base_out + rank * step_out), ly + uy * (base_out + rank * step_out))
                if abs(lat) > 0.05:
                    sgn = 1.0 if lat > 0 else -1.0
                    diag = abs(lat)
                    bend1 = (exit1[0] + ux * diag + tx * sgn * diag, exit1[1] + uy * diag + ty * sgn * diag)
                    tip1 = (bend1[0] + ux * 0.22, bend1[1] + uy * 0.22)
                    candidates_local.append([(lx, ly), exit1, bend1, tip1])
                    # Candidate 2: Half-fan 45-deg
                    diag2 = 0.5 * diag
                    bend2 = (exit1[0] + ux * diag2 + tx * sgn * diag2, exit1[1] + uy * diag2 + ty * sgn * diag2)
                    tip2 = (bend2[0] + ux * 0.20, bend2[1] + uy * 0.20)
                    candidates_local.append([(lx, ly), exit1, bend2, tip2])
                    # Candidate 3: Compact 45-deg fanout for tight surrounding passive corridors
                    short_out = 0.5 * pad_l + 0.12 + min(rank, 2) * 0.18
                    ex_s = (lx + ux * short_out, ly + uy * short_out)
                    diag3 = min(diag, 0.35)
                    bend3 = (ex_s[0] + ux * diag3 + tx * sgn * diag3, ex_s[1] + uy * diag3 + ty * sgn * diag3)
                    tip3 = (bend3[0] + ux * 0.12, bend3[1] + uy * 0.12)
                    candidates_local.append([(lx, ly), ex_s, bend3, tip3])
                else:
                    candidates_local.append([(lx, ly), (exit1[0] + ux * 0.35, exit1[1] + uy * 0.35)])

                is_inner_plane = net in plane_polys_by_net and net in pours
                # Only allow straight un-fanned stubs for inner-plane pins (where a tip via completes
                # the connection cleanly). Never emit un-fanned straight signal stubs at fine pitch,
                # which cannot widen the tip gap for Freerouting and can leave dangling track warnings.
                straight_candidates_local: list[list[tuple[float, float]]] = []
                if is_inner_plane:
                    for stagger_len in (0.55 + (k % 3) * 0.30, 0.55, 0.35):
                        straight_candidates_local.append([
                            (lx, ly),
                            (lx + ux * (0.5 * pad_l + stagger_len), ly + uy * (0.5 * pad_l + stagger_len)),
                        ])

                chosen_segs: list[dict] | None = None
                tip_world: tuple[float, float] | None = None
                used_straight_only = False
                for loc_pts in candidates_local:
                    w_pts = [transform(pt, (fp.x, fp.y), fp.rotation) for pt in loc_pts]
                    segs = ctx.validate_escape_stub(net, pad_layer, w_pts, stub_w, nc_clr)
                    if segs is not None:
                        chosen_segs = segs
                        tip_world = w_pts[-1]
                        break
                if chosen_segs is None and straight_candidates_local:
                    for loc_pts in straight_candidates_local:
                        w_pts = [transform(pt, (fp.x, fp.y), fp.rotation) for pt in loc_pts]
                        segs = ctx.validate_escape_stub(net, pad_layer, w_pts, stub_w, nc_clr)
                        if segs is not None:
                            chosen_segs = segs
                            tip_world = w_pts[-1]
                            used_straight_only = True
                            break

                if chosen_segs is None or tip_world is None:
                    row["failed"] = "perimeter_stub_blocked"
                    rows.append(row)
                    continue

                # If this fine-pitch pin belongs to an inner power/GND plane, try placing a
                # clean plane-tap via at or slightly past the fanned outer tip so S6a taps it cleanly.
                tapped_via: dict | None = None
                ext_segs_chosen: list[dict] = []
                if is_inner_plane:
                    vd = max(
                        float(nc.via_diameter) if nc else 0.50,
                        float(board.rules.get("min_via_diameter") or 0.0),
                        float(eff.get("min_via_diameter_mm") or 0.0),
                    )
                    vdr = max(
                        float(nc.via_drill) if nc else 0.25,
                        float(board.rules.get("min_through_drill") or 0.0),
                        float(eff.get("min_via_drill_mm") or 0.0),
                    )
                    min_ann = max(
                        float(board.rules.get("min_via_annular_width") or 0.0),
                        float(eff.get("min_via_annular_width_mm") or 0.0),
                    )
                    if 0.5 * (vd - vdr) + 1e-6 < min_ann:
                        vd = round(vdr + 2.0 * min_ann, 4)
                    plane_poly = plane_polys_by_net[net]
                    out_w_vec = transform((ux, uy), (0.0, 0.0), fp.rotation)
                    for ext_mm in (0.0, 0.35, 0.70, 1.15, 1.65):
                        cand_vxy = (tip_world[0] + out_w_vec[0] * ext_mm, tip_world[1] + out_w_vec[1] * ext_mm)
                        if not plane_poly.covers(Point(round(cand_vxy[0], 4), round(cand_vxy[1], 4))):
                            continue
                        ext_segs: list[dict] = []
                        if ext_mm > 1e-4:
                            es = ctx.validate_escape_stub(net, pad_layer, [tip_world, cand_vxy], stub_w, nc_clr)
                            if es is None:
                                continue
                            ext_segs = es
                        v_ok = ctx.validate_through_via_at(net, cand_vxy, nc_clr, vd, vdr)
                        if v_ok is not None:
                            tapped_via = v_ok
                            ext_segs_chosen = ext_segs
                            break

                if used_straight_only and tapped_via is None:
                    row["failed"] = "perimeter_stub_blocked"
                    rows.append(row)
                    continue

                all_segs = chosen_segs + ext_segs_chosen
                if tapped_via is not None:
                    merged_pts: list[tuple[float, float]] = list(all_segs[0]["points"])
                    for seg in all_segs[1:]:
                        for pt in seg["points"][1:]:
                            if math.hypot(pt[0] - merged_pts[-1][0], pt[1] - merged_pts[-1][1]) > 1e-4:
                                merged_pts.append(pt)
                    poly_track = {"layer": pad_layer, "width": stub_w, "net": net, "points": merged_pts}
                    ctx.register_copper(poly_track, add_hole=False)
                    new_copper.append(poly_track)
                    ctx.register_copper(tapped_via, add_hole=True)
                    new_copper.append(tapped_via)
                    tot_len = round(
                        sum(math.dist(merged_pts[j], merged_pts[j + 1]) for j in range(len(merged_pts) - 1)), 3,
                    )
                    target_plane_layer = min(pours[net])
                    row.update(
                        routed=True,
                        width_mm=stub_w,
                        length_mm=tot_len,
                        layer=target_plane_layer,
                        pad_layer=pad_layer,
                        kind="qfn_perimeter_plane_tap",
                        via_type="through",
                    )
                    handled.add((fp.ref, str(pad.number)))
                    tap_items.append((row, poly_track, tapped_via))
                else:
                    for seg in chosen_segs:
                        ctx.register_copper(seg, add_hole=False)
                    new_copper.extend(chosen_segs)
                    tot_len = round(sum(math.dist(s["points"][0], s["points"][1]) for s in chosen_segs), 3)
                    row.update(routed=True, width_mm=stub_w, length_mm=tot_len, layer=pad_layer)
                    if not is_inner_plane:
                        handled.add((fp.ref, str(pad.number)))
                pkg_routed += 1
                rows.append(row)

        if pkg_planned > 0:
            packages.append({
                "ref": fp.ref,
                "kind": "fine_pitch_perimeter",
                "pitch_mm": det["min_pitch_mm"],
                "planned": pkg_planned,
                "routed": pkg_routed,
            })

    return {"copper": new_copper, "rows": rows, "packages": packages, "taps": tap_items}
