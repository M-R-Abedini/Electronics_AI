# SPDX-License-Identifier: MIT
"""Board IR -> placement problem (S0/S1/S2b) and the Python reference of the core cost.

S1 fixed parts (architecture 5): locked footprints, plus -- until intent names
them in F2 -- mechanical parts without nets (holes, logos), connectors that sit
on the board edge, and parts that already overhang the outline.  The same set is
fixed for the expert in every comparison (principle P2).

S2b sides: ``expert`` keeps every part's side (comparisons, P2), ``top_only``
is assembly level 1 for a new design (architecture 4.3).

Net weights (declared parameters): signal nets 1.0 with crossing count; nets
reaching the board through a plane or pour 0.2 without crossings; ground nets 0.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field, replace

from ..eval.legality import (
    board_mask_obstacles,
    board_polygon,
    copper_layer_map,
    courtyard_polygon,
    has_opposite_side_copper,
    is_shield_cavity_eligible,
    placement_obstacle_holes,
    rule_area_rects,
)
from ..eval.metrics import PASSIVE_PREFIXES, zone_nets
from ..geometry import box_union, rotated_box
from ..intent import model
from ..ir import Board, Footprint, is_ground_net, is_power_net
from . import escape

WEIGHT_SIGNAL = 1.0
WEIGHT_PLANE_NET = 0.2
DECAP_AFFINITY_WEIGHT = 3.0  # local supply distance in mm, weighted relative to signal HPWL
CANDIDATE_DECAP_AFFINITY_WEIGHT = 1.0  # softer pull toward nearest valid candidate IC pad when target ref is unresolved
GAP_MM = 0.02  # declared: minimum courtyard gap (>= 20 um prevents touching-courtyard DRC)
LOCAL_BLOCK_WEIGHT = 2.0
SHEET_COHESION_WEIGHT = 0.35  # gentle sub-sheet macro cohesion on multi-sheet hierarchical designs (floorplan=True)
LOCAL_BLOCK_ROLES = frozenset({"crystal", "crystal_load_cap", "crystal_aux", "converter_inductor", "converter_diode",
                               "converter_control", "regulator_input_cap", "regulator_output_cap", "esd", "led_resistor"})
_NON_OVERHANGING_PREFIXES = frozenset({"TP", "C", "CP", "R", "RN", "L", "FB"})
DEFAULT_SA_FLAGS: dict[str, object] = {
    "front_blockers_all_movable": False,
    "front_ic_mutual_scale": 1.0,
    "via_gap_3site": False,
    "via_gap_weight": 2.0,
    "exempt_critical_reg_groups": False,
}
CRITICAL_REG_EXEMPT_ROLES: frozenset[str] = frozenset({
    "decap",
    "esd",
    "crystal_load_cap",
    "crystal_aux",
    "converter_inductor",
    "converter_diode",
    "converter_control",
    "regulator_input_cap",
    "regulator_output_cap",
})


def resolve_sa_flags(sa_flags: dict | None = None) -> dict[str, object]:
    """Merge optional G3 SA feature flags with defaults, rejecting unknown keys."""
    out = dict(DEFAULT_SA_FLAGS)
    if not sa_flags:
        return out
    unknown = set(sa_flags) - set(DEFAULT_SA_FLAGS)
    if unknown:
        raise ValueError(f"unknown sa_flags keys: {sorted(unknown)}")
    for k, v in sa_flags.items():
        if v is not None:
            out[k] = v
    out["front_blockers_all_movable"] = bool(out["front_blockers_all_movable"])
    out["front_ic_mutual_scale"] = float(out["front_ic_mutual_scale"])
    out["via_gap_3site"] = bool(out["via_gap_3site"])
    out["via_gap_weight"] = float(out["via_gap_weight"])
    out["exempt_critical_reg_groups"] = bool(out["exempt_critical_reg_groups"])
    return out


def _is_real_net(net: str | None) -> bool:
    return bool(net) and not net.startswith("unconnected-(")


def local_sub_boxes(fp: Footprint) -> list[tuple[float, float, float, float]]:
    """Decompose hollow/multi-island courtyards into disjoint local wall/island boxes.

    Returns ``[]`` for single convex/solid courtyards so the Rust core keeps its single
    ``Rect`` fast path. Hollow perimeter shields (one outer polygon with one interior
    hole) produce 4 wall strips plus any protruding pad boxes so eligible interior parts fit inside.
    """
    if len(fp.courtyard.polygons) == 1 and fp.courtyard.holes and len(fp.courtyard.holes[0]) == 1:
        outer = fp.courtyard.polygons[0]
        hole = fp.courtyard.holes[0][0]
        if len(outer) >= 3 and len(hole) >= 3:
            ox0, oy0 = min(p[0] for p in outer), min(p[1] for p in outer)
            ox1, oy1 = max(p[0] for p in outer), max(p[1] for p in outer)
            hx0, hy0 = min(p[0] for p in hole), min(p[1] for p in hole)
            hx1, hy1 = max(p[0] for p in hole), max(p[1] for p in hole)
            strips: list[tuple[float, float, float, float]] = []
            if hy0 > oy0 + 1e-4:
                strips.append((ox0, oy0, ox1, hy0))
            if oy1 > hy1 + 1e-4:
                strips.append((ox0, hy1, ox1, oy1))
            y_mid0, y_mid1 = max(oy0, hy0), min(oy1, hy1)
            if y_mid1 > y_mid0 + 1e-4:
                if hx0 > ox0 + 1e-4:
                    strips.append((ox0, y_mid0, hx0, y_mid1))
                if ox1 > hx1 + 1e-4:
                    strips.append((hx1, y_mid0, ox1, y_mid1))
            for pad in fp.pads:
                w, h = pad.size[0] + 0.08, pad.size[1] + 0.08
                rad = math.radians(pad.rotation)
                c, s = math.cos(rad), math.sin(rad)
                corners = [
                    (pad.local[0] + dx * c - dy * s, pad.local[1] + dx * s + dy * c)
                    for dx, dy in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))
                ]
                px0, py0 = min(p[0] for p in corners), min(p[1] for p in corners)
                px1, py1 = max(p[0] for p in corners), max(p[1] for p in corners)
                inside_wall = any(
                    px0 >= sx0 - 1e-4 and px1 <= sx1 + 1e-4 and py0 >= sy0 - 1e-4 and py1 <= sy1 + 1e-4
                    for sx0, sy0, sx1, sy1 in strips
                )
                if not inside_wall:
                    strips.append((px0, py0, px1, py1))
            if strips:
                return strips
    if len(fp.courtyard.polygons) > 1:
        islands = [
            (min(p[0] for p in poly), min(p[1] for p in poly), max(p[0] for p in poly), max(p[1] for p in poly))
            for poly in fp.courtyard.polygons if poly
        ]
        if len(islands) > 1:
            return islands
    return []


def local_box(fp: Footprint, *, pad_margin_mm: float = 0.08) -> tuple[float, float, float, float]:
    pts = [p for poly in fp.courtyard.polygons for p in poly]
    # Always enclose pads (even when a connector/IC pad protrudes beyond its file courtyard).
    for pad in fp.pads:
        w, h = pad.size[0] + pad_margin_mm, pad.size[1] + pad_margin_mm
        rad = math.radians(pad.rotation)
        c, s = math.cos(rad), math.sin(rad)
        for dx, dy in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)):
            pts.append((pad.local[0] + dx * c - dy * s, pad.local[1] + dx * s + dy * c))
    if not pts:
        return (-0.1, -0.1, 0.1, 0.1)
    base = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
    # Legacy/derived courtyards without explicit F.CrtYd/B.CrtYd wrap pads only, omitting bulky
    # physical bodies (radial electrolytics, shielded inductors, power diodes, shrouded headers).
    if fp.courtyard.source == "derived" and len(fp.courtyard.polygons) == 1 and not fp.courtyard.holes and fp.body_bounds_mm:
        bb = _local_body_box(fp, base)
        la = max(0.1, (base[2] - base[0]) * (base[3] - base[1]))
        ba = (bb[2] - bb[0]) * (bb[3] - bb[1])
        if ba >= 15.0 and 1.15 * la <= ba <= 12.0 * la:
            return bb
    return base


def fixed_parts(board: Board, intent: dict | None = None) -> dict[str, str]:
    """S1: reference -> reason for every part the placer must not move."""
    from .mechanical import interface_inventory

    if board.placement_anchors is not None:
        return {fp.ref: board.placement_anchors.get(fp.ref, "locked in the file") for fp in board.footprints
                if fp.locked or fp.ref in board.placement_anchors}
    out: dict[str, str] = {}
    outline = board_polygon(board)
    interfaces = {row["ref"]: row for row in interface_inventory(board, intent, outline=outline) if row["protected"]}
    for fp in board.footprints:
        if fp.locked:
            out[fp.ref] = "locked in the file"
            continue
        if not any(_is_real_net(p.net) for p in fp.pads):
            out[fp.ref] = "mechanical (no nets)"
            continue
        if fp.prefix == "FID" or "fiducial" in fp.lib_id.lower():
            out[fp.ref] = "mechanical (fiducial)"
            continue
        desc_mh = f"{fp.lib_id} {fp.value}".lower()
        max_drill_mm = max(
            (
                float(max(p.drill)) if isinstance(p.drill, (tuple, list)) else float(p.drill)
                for p in fp.pads
                if p.drill
            ),
            default=0.0,
        )
        is_mounting_hole = (
            fp.prefix in ("H", "MH", "HOLE", "MTG")
            or any(
                tok in desc_mh
                for tok in ("mountinghole", "mounting_hole", "mounting-hole", "mount_hole", "standoff", "mp_pad")
            )
            or (len(fp.pads) <= 2 and max_drill_mm >= 2.0)
        )
        if is_mounting_hole and all((not _is_real_net(p.net)) or is_ground_net(p.net) for p in fp.pads):
            out[fp.ref] = "mechanical (grounded mounting hole)"
            continue
        if fp.ref in interfaces:
            out[fp.ref] = interfaces[fp.ref]["reason"]
        shape = courtyard_polygon(fp)
        if shape is None or outline is None:
            continue
        if shape.difference(outline).area > 0.01 and fp.prefix not in _NON_OVERHANGING_PREFIXES:
            out.setdefault(fp.ref, "overhangs the board outline")
        elif fp.courtyard_area >= 500.0 and (
            any(p.kind in ("thru_hole", "np_thru_hole") for p in fp.pads)
            or bool(fp.courtyard.holes)
        ):
            # Oversized through-hole assemblies (e.g. elevated toroid/transformer) or hollow RF shield frames
            # that intentionally enclose/straddle multiple footprints in the authored board are mechanical anchors.
            if fp.courtyard.holes:
                out.setdefault(fp.ref, "mechanical (hollow RF shield frame)")
            else:
                overlaps = sum(
                    1 for other in board.footprints
                    if other.ref != fp.ref and other.side == fp.side
                    and (osh := courtyard_polygon(other)) is not None
                    and shape.intersection(osh).area > 0.01
                )
                if overlaps >= 5:
                    out.setdefault(fp.ref, "mechanical (oversized elevated through-hole assembly)")
    return dict(sorted(out.items()))


def assign_sides(board: Board, policy: str, fixed: dict[str, str], intent: dict | None = None) -> dict[str, str]:
    """S2b: side of every part.

    ``expert`` keeps input sides (P2); ``top_only`` is assembly level 1;
    ``level2_passives_back`` puts low-profile SMD decaps/passives onto B when top utilization is high;
    ``level3_two_sided`` balances movable SMD parts across F and B.
    """
    if policy == "expert":
        return {fp.ref: fp.side for fp in board.footprints}
    if policy == "top_only":
        return {fp.ref: (fp.side if fp.ref in fixed else "F") for fp in board.footprints}
    if policy in ("level2_passives_back", "level3_two_sided"):
        parts_meta = (intent or {}).get("parts", {})
        area = board.board_area_mm2 or 0.0
        l2_roles = frozenset({"decap", "pull_up", "pull_down", "series_resistor", "signal_passive", "test_point"})
        thresh = 0.50 if policy == "level2_passives_back" else 0.55

        def _is_offloadable(fp: Footprint) -> bool:
            if fp.ref in fixed or fp.is_through_hole or not is_shield_cavity_eligible(fp):
                return False
            if policy == "level3_two_sided":
                return True
            role = ((parts_meta.get(fp.ref, {}).get("role") or {}).get("value")) or ""
            return role in l2_roles

        # Order-invariant pass 1: fixed parts keep side; non-offloadable parts stay on F and reserve top area first.
        sides: dict[str, str] = {}
        top_used = 0.0
        offload_cands: list[Footprint] = []
        for fp in board.footprints:
            if fp.ref in fixed:
                sides[fp.ref] = fp.side
                if fp.side == "F":
                    top_used += fp.courtyard_area
            elif not _is_offloadable(fp):
                sides[fp.ref] = "F"
                top_used += fp.courtyard_area
            else:
                offload_cands.append(fp)

        # Order-invariant pass 2: sort offload candidates deterministically by role priority, size, and natural ref
        # (non-critical passives offload before decaps; independent of input .kicad_pcb footprint ordering).
        _role_keep_prio = {
            "decap": 0,
            "series_resistor": 1,
            "pull_up": 2,
            "pull_down": 2,
            "signal_passive": 3,
            "test_point": 4,
        }
        offload_cands.sort(
            key=lambda fp: (
                _role_keep_prio.get(((parts_meta.get(fp.ref, {}).get("role") or {}).get("value")) or "", 5),
                -round(fp.courtyard_area, 4),
                model.natural_key(fp.ref),
            )
        )
        for fp in offload_cands:
            if area > 0 and top_used > thresh * area:
                sides[fp.ref] = "B"
            else:
                sides[fp.ref] = "F"
                top_used += fp.courtyard_area
        return sides
    if policy == "auto_bga_backside":
        from ..route.bga_escape import detect_bga

        parts_meta = (intent or {}).get("parts", {})
        bga_sides: dict[str, str] = {}
        for fp in board.footprints:
            if detect_bga(fp) is not None:
                bga_sides[fp.ref] = fp.side
        sides = {fp.ref: fp.side for fp in board.footprints}
        if not bga_sides:
            return sides
        for fp in board.footprints:
            if fp.ref in fixed or fp.is_through_hole or not is_shield_cavity_eligible(fp):
                continue
            meta = parts_meta.get(fp.ref) or {}
            role = ((meta.get("role") or {}).get("value")) or ""
            if role != "decap":
                continue
            tc = meta.get("target")
            tref = ((tc.get("value") or {}).get("ref")) if tc and not model.is_uncertain(tc) else None
            if tref in bga_sides:
                sides[fp.ref] = "B" if bga_sides[tref] == "F" else "F"
        return sides
    raise ValueError(f"unknown side policy {policy!r}")


def _bga_backside_via_obstacles(
    board: Board,
    sides: dict[str, str],
) -> list[tuple[float, float, float, float, int]]:
    """Reserve BGA dogbone fanout via sites as opposite-side ``side_obstacles`` for ``auto_bga_backside``.

    Ensures backside BGA decoupling capacitors land strictly inside open via alleys rather than
    blocking BGA fanout dogbone vias.
    """
    from ..geometry import transform
    from ..route.bga_escape import _quadrant_offsets, detect_bga

    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    via_d = max(float(getattr(default_nc, "via_diameter", 0.45) or 0.45), float(board.rules.get("min_via_diameter") or 0.35), 0.30)
    clr = max(float(getattr(default_nc, "clearance", 0.125) or 0.125), float(board.rules.get("min_clearance") or 0.10), 0.10)
    via_r = 0.5 * via_d + 0.5 * clr + 0.05

    out: list[tuple[float, float, float, float, int]] = []
    for fp in board.footprints:
        bga = detect_bga(fp)
        if bga is None:
            continue
        opp_side = "B" if fp.side == "F" else "F"
        if not any(sides.get(other.ref) == opp_side and other.ref != fp.ref for other in board.footprints):
            continue
        side_code = 0 if opp_side == "F" else 1
        cx, cy, px, py = bga["cx"], bga["cy"], bga["pitch_x"], bga["pitch_y"]
        seen: set[tuple[int, int]] = set()
        for (_ci, _ri), pad in sorted(bga["grid"].items()):
            if not pad.net or pad.net.startswith("unconnected-("):
                continue
            ox, oy = _quadrant_offsets(pad.local[0], pad.local[1], cx, cy, px, py)[0]
            lx, ly = pad.local[0] + ox, pad.local[1] + oy
            wx, wy = transform((lx, ly), (fp.x, fp.y), fp.rotation)
            key = (round(wx * 20), round(wy * 20))
            if key in seen:
                continue
            seen.add(key)
            out.append((wx - via_r, wy - via_r, wx + via_r, wy + via_r, side_code))
    return out


@dataclass
class PlaceProblem:
    """Index maps between the IR and the Rust problem, and the arrays the core consumes."""

    board: Board
    refs: list[str]
    fixed: dict[str, str]
    sides: dict[str, str]
    parts: list[tuple] = field(default_factory=list)
    pins: list[tuple[int, float, float]] = field(default_factory=list)
    nets: list[tuple[list[int], float, bool]] = field(default_factory=list)
    net_names: list[str] = field(default_factory=list)
    affinities: list[tuple[list[int], float]] = field(default_factory=list)
    outers: list[list[tuple[float, float]]] = field(default_factory=list)
    holes: list[list[tuple[float, float]]] = field(default_factory=list)
    exits: dict[str, list[escape.Escape]] = field(default_factory=dict)
    sub_rects: list[list[tuple[float, float, float, float]]] = field(default_factory=list)
    cavity_eligible: list[bool] = field(default_factory=list)
    outline_locals: list[tuple[float, float, float, float]] = field(default_factory=list)
    obstacle_locals: list[tuple[float, float, float, float]] = field(default_factory=list)
    opp_locals: list[tuple[float, float, float, float] | None] = field(default_factory=list)
    side_obstacles: list[tuple[float, float, float, float, int]] = field(default_factory=list)
    clusters: list[list[int]] = field(default_factory=list)
    repulsions: list[tuple[int, int, float, float]] = field(default_factory=list)
    reg_groups: list[int] = field(default_factory=list)
    reg_axis_exempt: list[bool] = field(default_factory=list)
    w_reg: float = 0.0
    polarity_terms: list[tuple[int, int, int, list[tuple[int, float, float]], float]] = field(default_factory=list)
    chain_terms: list[tuple[list[int], list[tuple[int, int]], float, bool]] = field(default_factory=list)
    matched_pairs: list[tuple[int, int, int | None, float, float]] = field(default_factory=list)
    front_zones: list[tuple[int, float, float, float, float, list[int], float]] = field(default_factory=list)
    front_blockers: list[bool] = field(default_factory=list)
    front_ic_mutual_scale: float = 1.0
    via_gap_terms: list[tuple[int, int, int, float, float, float]] = field(default_factory=list)
    via_gap_3site: bool = False
    part_heights: list[float] = field(default_factory=list)
    height_zones: list[tuple[float, float, float, float, int, float]] = field(default_factory=list)
    domain_terms: list[tuple[int, list[list[tuple[float, float]]], list[int], bool, float]] = field(default_factory=list)
    domain_hard: list[bool] = field(default_factory=list)
    local_block_links: int = 0
    sheet_cohesion_links: int = 0

    def poses(self) -> list[tuple[float, float, int]]:
        return [(p[7], p[8], p[9]) for p in self.parts]


def _quarter(rotation: float) -> int:
    return round(rotation / 90.0) % 4


def _local_body_box(fp: Footprint, base_box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Union of ``base_box`` and the footprint's physical body bounds in local coordinates."""
    # World AABB of a non-orthogonal (e.g. 45-degree) footprint is inflated by sqrt(2); un-rotating
    # it would double-inflate by 2x linear (4x area), so only convert orthogonal footprints.
    if not fp.body_bounds_mm or abs(fp.rotation / 90.0 - round(fp.rotation / 90.0)) > 1e-3:
        return base_box
    bx0, by0, bx1, by1 = fp.body_bounds_mm
    rad = math.radians(fp.rotation)
    c, s = math.cos(rad), math.sin(rad)
    # Inverse of world = (fp.x + lx*c + ly*s, fp.y - lx*s + ly*c) (screen CCW)
    lx_vals, ly_vals = [], []
    for wx, wy in ((bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)):
        dx, dy = wx - fp.x, wy - fp.y
        lx_vals.append(dx * c - dy * s)
        ly_vals.append(dx * s + dy * c)
    return box_union(base_box, (min(lx_vals), min(ly_vals), max(lx_vals), max(ly_vals)))


def _opp_th_box(
    fp: Footprint,
    lmap: dict[str, str],
    margin: float,
    *,
    flip: bool = False,
) -> tuple[float, float, float, float] | None:
    """Local bounding box of pads that protrude onto the opposite copper side (TH pins, thermal vias, NPTH)."""
    pts: list[tuple[float, float]] = []
    for pad in fp.pads:
        if not has_opposite_side_copper(fp, pad, lmap):
            continue
        w, h = pad.size[0] + 2.0 * margin, pad.size[1] + 2.0 * margin
        rad = math.radians(pad.rotation)
        c, s = math.cos(rad), math.sin(rad)
        for dx, dy in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)):
            px = pad.local[0] + dx * c - dy * s
            py = pad.local[1] + dx * s + dy * c
            pts.append((px, -py if flip else py))
    if not pts:
        return None
    return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))


def _pad_outline_box(fp: Footprint, base_box: tuple[float, float, float, float], edge_clear: float) -> tuple[float, float, float, float]:
    """Union of ``base_box`` and every copper pad expanded by ``edge_clear`` (outline containment only)."""
    if edge_clear <= 0.0 or not fp.pads:
        return base_box
    margin = edge_clear + 0.03
    x0, y0, x1, y1 = base_box
    for pad in fp.pads:
        w, h = pad.size[0] + 2.0 * margin, pad.size[1] + 2.0 * margin
        rad = math.radians(pad.rotation)
        c, s = math.cos(rad), math.sin(rad)
        for dx, dy in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)):
            px = pad.local[0] + dx * c - dy * s
            py = pad.local[1] + dx * s + dy * c
            x0, y0, x1, y1 = min(x0, px), min(y0, py), max(x1, px), max(y1, py)
    return (x0, y0, x1, y1)


def side_obstacle_rects(board: Board, fixed: set[str]) -> list[tuple[float, float, float, float, int]]:
    """Per-side fixed obstacles: 0/1 = same-side silkscreen only, 2/3 = same-side AND opp-side TH pads."""
    out: list[tuple[float, float, float, float, int]] = []
    for _uid, side, poly in board_mask_obstacles(board, fixed):
        if poly.is_empty:
            continue
        bx0, by0, bx1, by1 = poly.bounds
        out.append((bx0 - 0.04, by0 - 0.04, bx1 + 0.04, by1 + 0.04, 2 if side == "F" else 3))
    # Fixed fiducials require a >= 1.016 mm copper/mask optical keepout on their own side only
    # (blocks same-side parts and opposite-side TH pads without blocking opposite-side SMD parts).
    lmap = copper_layer_map(board)
    for ra in board.rule_areas:
        ko = ra.get("keepout") or {}
        blocks_parts = bool(
            ko.get("footprints")
            or ko.get("pads")
            or (ko.get("tracks") and ko.get("vias") and ko.get("zones"))
        )
        if not blocks_parts:
            continue
        ra_layers = {lmap.get(lname, lname) for lname in (ra.get("layers") or ())}
        side_codes = []
        if "F.Cu" in ra_layers:
            side_codes.append(2)
        if "B.Cu" in ra_layers:
            side_codes.append(3)
        if not side_codes:
            continue
        for bx0, by0, bx1, by1 in rule_area_rects(ra, pad_mm=0.05):
            if bx1 <= bx0 or by1 <= by0:
                continue
            for sc in side_codes:
                out.append((bx0, by0, bx1, by1, sc))
    for fp_fix in board.footprints:
        if fp_fix.ref not in fixed:
            continue
        if fp_fix.prefix == "FID" or "fiducial" in fp_fix.lib_id.lower():
            side_idx = 2 if fp_fix.side == "F" else 3
            for pad in fp_fix.pads:
                wx, wy = fp_fix.pad_world(pad)
                rx = pad.size[0] / 2.0 + 1.10
                ry = pad.size[1] / 2.0 + 1.10
                out.append((wx - rx, wy - ry, wx + rx, wy + ry, side_idx))
    board_area = float(board.board_area_mm2 or 0.0)
    # Protect stationary locked/netless board-level copper graphics (e.g. locked RF CPWG artwork)
    # so movable parts never land on top of preserved custom copper shapes.
    cu_clr = max(float(board.rules.get("min_clearance") or 0.15), 0.15)
    for cg in board.copper_graphics:
        if not (cg.get("locked") or not cg.get("net")):
            continue
        side_cg = cg.get("side")
        if side_cg not in ("F", "B"):
            continue
        area_cg = float(cg.get("area_mm2") or 0.0)
        if board_area > 0.0 and area_cg >= 0.35 * board_area:
            continue
        bx0, by0, bx1, by1 = cg["bounds_mm"]
        if bx1 > bx0 and by1 > by0:
            out.append((bx0 - cu_clr, by0 - cu_clr, bx1 + cu_clr, by1 + cu_clr, 2 if side_cg == "F" else 3))
    # Precompute input-board movable footprint bounding boxes per side so decorative board-level
    # silkscreen lines/annotations that already cross footprints (e.g. antmicro_usbc_pd's 81 silk lines)
    # are not turned into hard impassable placement walls.
    movable_fp_boxes: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    for fp in board.footprints:
        if fp.ref in fixed or fp.locked:
            continue
        side_k = fp.side if fp.side in movable_fp_boxes else "F"
        movable_fp_boxes[side_k].append(fp.box())

    def _overlaps_input_movable(side_k: str, x0: float, y0: float, x1: float, y1: float) -> bool:
        for fx0, fy0, fx1, fy1 in movable_fp_boxes.get(side_k, ()):
            if x0 < fx1 - 1e-4 and x1 > fx0 + 1e-4 and y0 < fy1 - 1e-4 and y1 > fy0 + 1e-4:
                return True
        return False

    text_area_by_side = {"F": 0.0, "B": 0.0}
    for row in board.artwork:
        kind = row.get("kind") or ("text" if row.get("label") else "graphic")
        if kind == "text":
            bx0, by0, bx1, by1 = row["bounds_mm"]
            text_area_by_side[row["side"]] = text_area_by_side.get(row["side"], 0.0) + max(0.0, (bx1 - bx0) * (by1 - by0))
    for row in board.artwork:
        bx0, by0, bx1, by1 = row["bounds_mm"]
        if bx1 <= bx0 or by1 <= by0:
            continue
        side_idx = 0 if row["side"] == "F" else 1
        label = (row.get("label") or "").lower()
        kind = row.get("kind") or ("barcode" if ("qr" in label or "barcode" in label) else ("text" if label else "graphic"))
        if kind == "barcode":
            # KiCad 10 enforces a 1.0 mm visual separation clearance around PCB_BARCODE items.
            m = 1.05
            out.append((bx0 - m, by0 - m, bx1 + m, by1 + m, side_idx + 2))
        elif kind == "artwork_footprint":
            m = 0.05
            out.append((bx0 - m, by0 - m, bx1 + m, by1 + m, side_idx))
        elif kind == "graphic":
            if not _overlaps_input_movable(row["side"], bx0, by0, bx1, by1):
                m = 0.05
                out.append((bx0 - m, by0 - m, bx1 + m, by1 + m, side_idx))
        else:
            if (
                (board_area <= 0.0 or text_area_by_side.get(row["side"], 0.0) <= 0.30 * board_area)
                and not _overlaps_input_movable(row["side"], bx0, by0, bx1, by1)
            ):
                m = 0.05
                out.append((bx0 - m, by0 - m, bx1 + m, by1 + m, side_idx))
    return out


def _normalize_value_key(value: str | None) -> str:
    """Normalize passive values so '100nF', '100n', '0.1uF' match as identical decaps."""
    import re

    raw = (value or "").strip().lower().replace(" ", "")
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(p|n|u|µ|m)?f?$", raw)
    if not m:
        return raw
    num = float(m.group(1))
    unit = m.group(2) or ""
    scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0}[unit]
    return f"{num * scale:.6g}F"


def assign_identical_decaps(board: Board, intent: dict | None) -> dict[str, str]:
    """Dynamic 1-to-1 Hungarian assignment for identical decaps targeting a multi-pin IC rail.

    When >=2 decaps with identical ``(target_ref, net, lib_id, value)`` target an IC with
    >=2 supply pins on that rail (and no explicit per-decap ``pins`` pin-lock in intent),
    spread them 1-to-1 across the IC's distinct supply pins using deterministic Hungarian
    matching (schematic position if available, else pin-spread order). Never alters netlist.
    """
    if not intent:
        return {}
    import numpy as np
    from scipy.optimize import linear_sum_assignment

    parts = intent.get("parts") or {}
    by_ref = {fp.ref: fp for fp in board.footprints}
    groups: dict[tuple[str, str, str, str], list[str]] = {}
    for ref, meta in sorted(parts.items()):
        role = meta.get("role")
        claim = meta.get("target")
        if model.is_uncertain(role) or role.get("value") != "decap" or not claim or model.is_uncertain(claim):
            continue
        tv = claim.get("value") or {}
        tref, net = tv.get("ref"), tv.get("net")
        explicit_pins = [str(p) for p in (tv.get("pins") or ())]
        # Skip ONLY when a single exact supply pin is already locked; when >=2 pins are listed
        # (the standard output of infer.draft), spread identical decaps 1-to-1 across those pins.
        if not tref or not net or is_ground_net(net) or len(explicit_pins) == 1:
            continue
        if ref not in by_ref or tref not in by_ref:
            continue
        fp = by_ref[ref]
        if fp.locked or len(fp.pads) != 2:
            continue
        pin_scope = tuple(sorted(explicit_pins, key=model.natural_key))
        key = (tref, net, fp.lib_id, _normalize_value_key(fp.value), pin_scope)
        groups.setdefault(key, []).append(ref)

    assigned: dict[str, str] = {}
    for (tref, net, _lib, _val, pin_scope), decap_refs in sorted(groups.items()):
        if len(decap_refs) < 2:
            continue
        ic = by_ref[tref]
        scope_set = set(pin_scope)
        ic_pads = [p for p in ic.pads if p.net == net and (not scope_set or str(p.number) in scope_set)]
        if len(ic_pads) < 2:
            continue
        # Deterministic angular order of IC supply pins around IC pad centroid
        wpts = [ic.pad_world(p) for p in ic_pads]
        cx = sum(pt[0] for pt in wpts) / len(wpts)
        cy = sum(pt[1] for pt in wpts) / len(wpts)
        ic_pads_sorted = sorted(
            zip(ic_pads, wpts, strict=True),
            key=lambda item: (math.atan2(item[1][1] - cy, item[1][0] - cx), str(item[0].number)),
        )
        decap_sorted = sorted(decap_refs, key=model.natural_key)
        n_dec = len(decap_sorted)
        n_pin = len(ic_pads_sorted)
        # If more decaps than pins, tile pins cyclically so every decap gets a pin.
        cols = [ic_pads_sorted[k % n_pin] for k in range(max(n_dec, n_pin))]
        cost = np.zeros((n_dec, len(cols)), dtype=float)
        use_sch = all(by_ref[r].schematic_position is not None for r in decap_sorted) and ic.schematic_position is not None
        for r_i, dref in enumerate(decap_sorted):
            dfp = by_ref[dref]
            for c_i, (pad, pxy) in enumerate(cols):
                if use_sch:
                    # Schematic proximity tie-broken by natural pin order
                    sx, sy = dfp.schematic_position
                    ix, iy = ic.schematic_position
                    ang_d = math.atan2(sy - iy, sx - ix)
                    ang_p = math.atan2(pxy[1] - cy, pxy[0] - cx)
                    da = abs(math.atan2(math.sin(ang_d - ang_p), math.cos(ang_d - ang_p)))
                    cost[r_i, c_i] = da + 1e-4 * c_i
                else:
                    cost[r_i, c_i] = math.hypot(dfp.x - pxy[0], dfp.y - pxy[1]) + 1e-4 * c_i
        row_ind, col_ind = linear_sum_assignment(cost)
        for r_i, c_i in zip(row_ind, col_ind, strict=True):
            assigned[decap_sorted[r_i]] = str(cols[c_i][0].number)
    return assigned


def _inject_power_w_repulsions(
    board: Board,
    pb: PlaceProblem,
    intent: dict | None,
    ref_to_idx: dict[str, int],
) -> None:
    """Wire datasheet/user ``intent['power_w']`` dissipation into thermal repulsions (Phase 1A)."""
    power_map = (intent or {}).get("power_w") or {}
    if not power_map:
        return
    hot_parts: list[tuple[str, int, float]] = []
    for ref, claim in sorted(power_map.items()):
        if model.is_uncertain(claim) or ref not in ref_to_idx:
            continue
        watts = float(claim.get("value") or 0.0)
        if watts >= 0.5:
            hot_parts.append((ref, ref_to_idx[ref], watts))
    if not hot_parts:
        return

    parts_meta = (intent or {}).get("parts") or {}
    sensitive_roles = frozenset({"crystal", "oscillator", "crystal_load_cap"})
    sensitive_kw = ("vref", "lm4040", "ref30", "adr45", "ads12", "adc", "dac", "ina", "opamp", "sensor", "ntc", "therm", "electrolytic", "cp_radial")
    sensitive_idxs: set[int] = set()
    hot_idx_set = {idx for _, idx, _ in hot_parts}
    for idx, fp in enumerate(board.footprints):
        if idx in hot_idx_set:
            continue
        role = ((parts_meta.get(fp.ref, {}).get("role") or {}).get("value")) or ""
        desc = f"{fp.value} {fp.lib_id} {fp.description}".lower()
        if role in sensitive_roles or any(kw in desc for kw in sensitive_kw):
            sensitive_idxs.add(idx)

    existing_max: dict[tuple[int, int], float] = {}
    for a, b, d_mm, _w in pb.repulsions:
        pk = (min(a, b), max(a, b))
        existing_max[pk] = max(existing_max.get(pk, 0.0), float(d_mm))

    # Hot-to-hot thermal spreading
    for i_h in range(len(hot_parts)):
        _, ia, wa = hot_parts[i_h]
        for j_h in range(i_h + 1, len(hot_parts)):
            _, ib, wb = hot_parts[j_h]
            if pb.parts[ia][5] and pb.parts[ib][5]:
                continue
            min_mm = min(15.0, max(5.0, 4.0 + 2.0 * min(wa, wb)))
            pk = (min(ia, ib), max(ia, ib))
            if existing_max.get(pk, 0.0) < min_mm:
                pb.repulsions.append((ia, ib, round(min_mm, 2), 4.0))
                existing_max[pk] = min_mm

    # Hot-to-sensitive thermal protection (crystals, electrolytics, VREF/ADC/sensors)
    for _ref, ih, watts in hot_parts:
        min_mm = min(18.0, max(8.0, 6.0 + 2.0 * watts))
        for isens in sorted(sensitive_idxs):
            if pb.parts[ih][5] and pb.parts[isens][5]:
                continue
            pk = (min(ih, isens), max(ih, isens))
            if existing_max.get(pk, 0.0) < min_mm:
                pb.repulsions.append((ih, isens, round(min_mm, 2), 5.0))
                existing_max[pk] = min_mm


def _inject_breathing_repulsions(
    board: Board,
    pb: PlaceProblem,
    intent: dict | None,
    ref_to_idx: dict[str, int],
) -> None:
    """Utilization-aware breathing margins on roomy boards (area >= 2000 mm^2, utilization < 40%).

    Prevents hot power bricks / axial power resistors from crowding electrolytic capacitors and
    non-direct passives, and preserves finger/shroud mating clearance around pin headers next to
    bulky SMB/SMC TVS diodes or electrolytic capacitors. Completely inactive on dense boards
    (utilization >= 40%) or miniature boards (< 2000 mm^2) so tight layouts never lose feasibility.
    """
    board_area = float(board.board_area_mm2 or 0.0)
    if board_area <= 0.0:
        from ..eval import legality

        bpoly = legality.board_polygon(board)
        board_area = float(bpoly.area) if bpoly is not None else 0.0
    if board_area < 2000.0:
        return
    top_cy = sum(float(fp.courtyard_area or 0.0) for fp in board.footprints if pb.sides.get(fp.ref, fp.side) == "F")
    if (top_cy / board_area) >= 0.40:
        return

    from ..eval.emc_safety import (
        is_bulky_tvs_or_electrolytic,
        is_electrolytic_cap,
        is_hot_module_or_power_resistor,
        is_pin_header,
    )

    existing_max: dict[tuple[int, int], float] = {}
    for a, b, d_mm, _w in pb.repulsions:
        pk = (min(a, b), max(a, b))
        existing_max[pk] = max(existing_max.get(pk, 0.0), float(d_mm))

    def _add_soft(ia: int, ib: int, min_mm: float, weight: float) -> None:
        if ia == ib or (pb.parts[ia][5] and pb.parts[ib][5]):
            return
        pk = (min(ia, ib), max(ia, ib))
        if existing_max.get(pk, 0.0) < min_mm:
            pb.repulsions.append((ia, ib, round(min_mm, 2), weight))
            existing_max[pk] = min_mm

    hot_mods = [fp for fp in board.footprints if fp.ref in ref_to_idx and is_hot_module_or_power_resistor(fp, intent)]
    for hfp in hot_mods:
        ih = ref_to_idx[hfp.ref]
        h_sig = {n for n in hfp.nets if n and not is_ground_net(n)}
        for ofp in board.footprints:
            if ofp.ref == hfp.ref or ofp.ref not in ref_to_idx:
                continue
            if pb.sides.get(ofp.ref, ofp.side) != pb.sides.get(hfp.ref, hfp.side):
                continue
            io = ref_to_idx[ofp.ref]
            if is_electrolytic_cap(ofp):
                _add_soft(ih, io, 2.2, 3.0)
            elif (
                ofp.prefix in ("L", "C")
                and not any(p.kind == "thru_hole" for p in ofp.pads)
                and not bool(h_sig & {n for n in ofp.nets if n and not is_ground_net(n)})
            ):
                _add_soft(ih, io, 1.8, 2.0)

    headers = [fp for fp in board.footprints if fp.ref in ref_to_idx and is_pin_header(fp, intent)]
    bulky = [fp for fp in board.footprints if fp.ref in ref_to_idx and is_bulky_tvs_or_electrolytic(fp)]
    for hfp in headers:
        ih = ref_to_idx[hfp.ref]
        for bfp in bulky:
            if bfp.ref == hfp.ref:
                continue
            if pb.sides.get(bfp.ref, bfp.side) != pb.sides.get(hfp.ref, hfp.side):
                continue
            _add_soft(ih, ref_to_idx[bfp.ref], 2.0, 3.0)


def _populate_precision_terms(
    board: Board,
    pb: PlaceProblem,
    intent: dict | None,
    part_pins: dict[tuple[str, str], list[tuple[str, int]]],
    ref_to_idx: dict[str, int],
    pin_of: dict[str, list[int]],
    parts_meta: dict[str, dict],
    *,
    include_auto: bool,
    sa_flags: dict | None = None,
) -> None:
    """Populate Phase 1A Rust O(1) precision terms (polarity, chains, matched_pairs, fronts, via_gap)."""
    flags = resolve_sa_flags(sa_flags)
    all_movable_blockers = bool(flags["front_blockers_all_movable"])
    via_gap_weight = float(flags["via_gap_weight"])
    pb.front_ic_mutual_scale = float(flags["front_ic_mutual_scale"])
    pb.via_gap_3site = bool(flags["via_gap_3site"])

    n_parts = len(board.footprints)
    pb.reg_axis_exempt = [False] * n_parts
    pb.front_blockers = [False] * n_parts
    is_small_mask = [False] * n_parts

    # Map pin index -> local (lx, ly) and part index
    part_pin_indices: list[list[int]] = [[] for _ in range(n_parts)]
    for pidx, (p_i, _lx, _ly) in enumerate(pb.pins):
        part_pin_indices[p_i].append(pidx)

    # Precompute IC outward cardinal normal per IC pin in IC-local coordinates
    ic_pin_normals: dict[int, tuple[float, float]] = {}
    ic_indices: list[int] = []
    for idx, fp in enumerate(board.footprints):
        is_small = 2 <= len(fp.pads) <= 4 and fp.prefix in ("C", "R", "L", "FB", "D")
        is_small_mask[idx] = is_small
        if all_movable_blockers:
            pb.front_blockers[idx] = (not pb.parts[idx][5]) and fp.prefix not in ("H", "MH", "FID", "TP")
        else:
            pb.front_blockers[idx] = is_small
        if len(fp.pads) >= 8 and fp.prefix not in ("J", "P", "H", "MH", "TP", "CN", "CON"):
            ic_indices.append(idx)
            pidxs = part_pin_indices[idx]
            if not pidxs:
                continue
            lcx = sum(pb.pins[k][1] for k in pidxs) / len(pidxs)
            lcy = sum(pb.pins[k][2] for k in pidxs) / len(pidxs)
            for k in pidxs:
                dx = pb.pins[k][1] - lcx
                dy = pb.pins[k][2] - lcy
                if math.hypot(dx, dy) < 0.5:
                    continue
                if abs(dx) >= abs(dy):
                    ic_pin_normals[k] = (1.0 if dx > 0 else -1.0, 0.0)
                else:
                    ic_pin_normals[k] = (0.0, 1.0 if dy > 0 else -1.0)

    # 1. Explicit intent chains & matched_pairs (always honored when present in intent)
    seen_chains: set[tuple[int, ...]] = set()

    def _add_chain(refs: list[str], weight: float, rf_inline: bool) -> None:
        idxs = [ref_to_idx[r] for r in refs if r in ref_to_idx]
        if len(idxs) < 3 or len(set(idxs)) != len(idxs):
            return
        key = tuple(idxs)
        if key in seen_chains:
            return
        seen_chains.add(key)
        # Resolve per-hop pin pairs when consecutive parts share a unique signal net
        hop_pins: list[tuple[int, int]] = []
        valid_hops = True
        for a_i, b_i in itertools.pairwise(idxs):
            shared = sorted(
                n for n in (board.footprints[a_i].nets & board.footprints[b_i].nets)
                if n and not is_ground_net(n)
            )
            if len(shared) == 1:
                pa = part_pins.get((pb.refs[a_i], shared[0]), [])
                pb_p = part_pins.get((pb.refs[b_i], shared[0]), [])
                if len(pa) == 1 and len(pb_p) == 1:
                    hop_pins.append((pa[0][1], pb_p[0][1]))
                    continue
            valid_hops = False
            break
        pb.chain_terms.append((idxs, hop_pins if valid_hops else [], weight, rf_inline))
        for mid in idxs[1:-1]:
            pb.reg_axis_exempt[mid] = True

    for c_claim in (intent or {}).get("chains", []):
        if model.is_uncertain(c_claim):
            continue
        cv = c_claim.get("value") or {}
        w = float(cv.get("weight", 2.5))
        if not model.is_hard(c_claim):
            w *= 0.6
        _add_chain(list(cv.get("refs") or ()), w, cv.get("kind") == "rf_inline")

    seen_pairs: set[tuple[int, int]] = set()

    def _add_matched_pair(ref_a: str, ref_b: str, anchor: str | None, weight: float, max_sep: float) -> None:
        ia, ib = ref_to_idx.get(ref_a), ref_to_idx.get(ref_b)
        if ia is None or ib is None or ia == ib:
            return
        pk = (min(ia, ib), max(ia, ib))
        if pk in seen_pairs:
            return
        seen_pairs.add(pk)
        anc_i = ref_to_idx.get(anchor) if anchor else None
        pb.matched_pairs.append((pk[0], pk[1], anc_i, weight, max_sep))
        pb.reg_axis_exempt[pk[0]] = True
        pb.reg_axis_exempt[pk[1]] = True

    for mp_claim in (intent or {}).get("matched_pairs", []):
        if model.is_uncertain(mp_claim):
            continue
        mv = mp_claim.get("value") or {}
        w = float(mv.get("weight", 3.0))
        if not model.is_hard(mp_claim):
            w *= 0.6
        _add_matched_pair(mv["ref_a"], mv["ref_b"], mv.get("anchor"), w, float(mv.get("max_sep_mm", 4.5)))

    if not include_auto:
        return

    # 2. Auto-derived PolarityTerm & ViaGapTerm for 2-pin decaps / ESD / IC-local shunts
    default_nc = next((c for c in board.netclasses if c.name == "Default"), board.netclasses[0] if board.netclasses else None)
    via_d = max(float(getattr(default_nc, "via_diameter", 0.5) or 0.5), float(board.rules.get("min_via_diameter") or 0.4))
    clr = max(float(getattr(default_nc, "clearance", 0.15) or 0.15), float(board.rules.get("min_clearance") or 0.125))
    track_w = max(float(getattr(default_nc, "track_width", 0.15) or 0.15), float(board.rules.get("min_track_width") or 0.125))

    # Pre-index IC pins by non-GND net for fallback target resolution
    ic_pins_by_net: dict[str, list[tuple[int, float, float]]] = {}
    for ic_i in ic_indices:
        ic_fp = board.footprints[ic_i]
        for net_n in sorted(ic_fp.nets):
            if not net_n or is_ground_net(net_n):
                continue
            for _pnum, pidx in part_pins.get((ic_fp.ref, net_n), []):
                nx, ny = ic_pin_normals.get(pidx, (0.0, 0.0))
                ic_pins_by_net.setdefault(net_n, []).append((pidx, nx, ny))

    for idx, fp in enumerate(board.footprints):
        role = ((parts_meta.get(fp.ref, {}).get("role") or {}).get("value")) or ""
        if role in ("decap", "esd", "crystal_load_cap", "regulator_input_cap", "regulator_output_cap"):
            pb.reg_axis_exempt[idx] = True
        if pb.parts[idx][5] or len(fp.pads) != 2 or not is_small_mask[idx]:
            continue
        gnd_pads = [p for p in fp.pads if p.net and is_ground_net(p.net)]
        sig_pads = [p for p in fp.pads if p.net and not is_ground_net(p.net)]
        if len(gnd_pads) != 1 or len(sig_pads) != 1:
            continue
        g_list = part_pins.get((fp.ref, gnd_pads[0].net), [])
        s_list = part_pins.get((fp.ref, sig_pads[0].net), [])
        if len(g_list) != 1 or len(s_list) != 1:
            continue
        g_pidx, s_pidx = g_list[0][1], s_list[0][1]
        snet = sig_pads[0].net

        # Resolve target pins (prefer explicit intent target ref/pins; else IC pins on snet)
        t_claim = (parts_meta.get(fp.ref) or {}).get("target")
        targets: list[tuple[int, float, float]] = []
        if t_claim and not model.is_uncertain(t_claim):
            tv = t_claim.get("value") or {}
            tref = tv.get("ref")
            tnums = set(tv.get("pins") or ())
            if tref and tref in ref_to_idx and tref != fp.ref:
                for pnum, pidx in part_pins.get((tref, snet), []):
                    if not tnums or pnum in tnums:
                        nx, ny = ic_pin_normals.get(pidx, (0.0, 0.0))
                        targets.append((pidx, nx, ny))
        if not targets:
            targets = ic_pins_by_net.get(snet, [])[:16]
        if targets:
            pol_w = 6.0 if role == "esd" else 4.5
            pb.polarity_terms.append((idx, s_pidx, g_pidx, targets, pol_w))
            pb.reg_axis_exempt[idx] = True
            # Add fast GND via-gap landing probe outward from GND pad (courtyards already carry clearance)
            pad_span = max(float(gnd_pads[0].size[0]), float(gnd_pads[0].size[1]))
            via_r_probe = via_d / 2.0 + 0.5 * clr
            probe_off = max(pad_span * 0.5 + via_r_probe + 0.04, 0.58)
            pb.via_gap_terms.append((idx, g_pidx, s_pidx, via_r_probe, probe_off, via_gap_weight))

    # 3. Auto-derived matched pairs: crystal load caps + diff-pair symmetric 2-pin passives
    xtal_caps: dict[str, list[str]] = {}
    for ref, meta in sorted(parts_meta.items()):
        if ((meta.get("role") or {}).get("value")) == "crystal_load_cap":
            tref = ((meta.get("target") or {}).get("value") or {}).get("ref")
            if tref:
                xtal_caps.setdefault(tref, []).append(ref)
    for xtal_ref, caps in sorted(xtal_caps.items()):
        if len(caps) == 2:
            _add_matched_pair(caps[0], caps[1], xtal_ref, 3.5, 4.0)

    for dp_claim in (intent or {}).get("diff_pairs", []):
        if model.is_uncertain(dp_claim):
            continue
        dv = dp_claim.get("value") or {}
        pnet, nnet = dv.get("positive"), dv.get("negative")
        if not pnet or not nnet:
            continue
        p_parts = {pb.refs[pb.pins[k][0]] for k in pin_of.get(pnet, [])}
        n_parts = {pb.refs[pb.pins[k][0]] for k in pin_of.get(nnet, [])}
        # Find pairs of identical 2-pin passives (one on P, one on N, same lib_id & prefix)
        p_pass = [r for r in sorted(p_parts - n_parts) if len(board.fp(r).pads) == 2 and board.fp(r).prefix in ("C", "R", "L")]
        n_pass = [r for r in sorted(n_parts - p_parts) if len(board.fp(r).pads) == 2 and board.fp(r).prefix in ("C", "R", "L")]
        shared_ics = [r for r in sorted(p_parts & n_parts) if len(board.fp(r).pads) >= 4]
        anchor = shared_ics[0] if shared_ics else None
        for rp in p_pass:
            fp_p = board.fp(rp)
            for rn in n_pass:
                fp_n = board.fp(rn)
                if fp_p.lib_id == fp_n.lib_id and fp_p.prefix == fp_n.prefix:
                    _add_matched_pair(rp, rn, anchor, 3.0, 4.5)
                    break

    # 4. Auto-derived RF inline chains from intent blocks(kind="rf_chain") & converter power chains
    for bclaim in (intent or {}).get("blocks", []):
        if model.is_uncertain(bclaim):
            continue
        bv = bclaim.get("value") or {}
        if bv.get("kind") == "rf_chain":
            members = list(bv.get("members") or ())
            if len(members) >= 3:
                _add_chain(members, 3.5, True)

    # 4b. Auto-derived switching gate-drive chains (driver IC -> gate resistor -> power MOSFET),
    #     surge/clamp TVS proximity to power switches, and precision analog Kelvin/AFE chains & matched pairs.
    from ..eval.emc_safety import (
        _POWER_SEMI_PKG_RE,
        _SURGE_TVS_RE,
        classify_instrumentation_thermal_parts,
    )
    from ..intent.infer import _parse_ohms

    analog_refs_auto, hot_power_auto = classify_instrumentation_thermal_parts(board, intent)
    # Build non-GND/non-power net -> refs lookup
    sig_net_refs: dict[str, list[str]] = {}
    for fp in board.footprints:
        for net_n in sorted(fp.nets):
            if net_n and not net_n.startswith("unconnected-(") and not is_ground_net(net_n):
                sig_net_refs.setdefault(net_n, []).append(fp.ref)

    power_switches = [
        fp for fp in board.footprints
        if fp.prefix == "Q"
        and len(fp.pads) >= 3
        and (
            fp.ref in hot_power_auto
            or bool(_POWER_SEMI_PKG_RE.search(f"{fp.value} {fp.lib_id}"))
            or (fp.courtyard_area or 0.0) >= 15.0
        )
    ]
    for qfp in power_switches:
        q_idx = ref_to_idx.get(qfp.ref)
        if q_idx is None:
            continue
        # Gate-drive chain: IC -> 2-pin gate resistor (1..220 Ohm) -> Q*
        for qnet in sorted(qfp.nets):
            if not qnet or is_ground_net(qnet) or is_power_net(qnet):
                continue
            for r_ref in sig_net_refs.get(qnet, ()):
                if r_ref == qfp.ref:
                    continue
                rfp = board.fp(r_ref)
                if rfp.prefix != "R" or len(rfp.pads) != 2:
                    continue
                ohms = _parse_ohms(rfp.value or "")
                if ohms is not None and not (0.5 <= ohms <= 250.0):
                    continue
                other_nets = [n for n in sorted(rfp.nets) if n and n != qnet and not is_ground_net(n)]
                for drv_net in other_nets:
                    for d_ref in sig_net_refs.get(drv_net, ()):
                        if d_ref in (qfp.ref, r_ref):
                            continue
                        dfp = board.fp(d_ref)
                        if dfp.prefix in ("U", "IC") and len(dfp.pads) >= 4:
                            _add_chain([d_ref, r_ref, qfp.ref], 3.5, False)
                            break
        # Surge/clamp TVS diode sharing a protected high-power/switching net with Q*
        for qnet in sorted(qfp.nets):
            if not qnet or is_ground_net(qnet):
                continue
            for d_ref in sig_net_refs.get(qnet, ()):
                if d_ref == qfp.ref:
                    continue
                dfp = board.fp(d_ref)
                if dfp.prefix != "D" or len(dfp.pads) != 2:
                    continue
                if not _SURGE_TVS_RE.search(f"{dfp.value} {dfp.lib_id}"):
                    continue
                d_idx = ref_to_idx.get(d_ref)
                if d_idx is None or pb.parts[d_idx][5]:
                    continue
                # Pull surge TVS directly to the clamped power switch pad(s) + high affinity
                d_sig = part_pins.get((d_ref, qnet), [])
                q_sig = part_pins.get((qfp.ref, qnet), [])
                if d_sig and q_sig:
                    pb.affinities.append(([d_sig[0][1], q_sig[0][1]], 12.0))
                    pb.reg_axis_exempt[d_idx] = True

    # Precision analog AFE: matched symmetric passive pairs (Kelvin sense / bridge) & multi-stage AFE chains
    for aref in sorted(analog_refs_auto):
        afp = board.fp(aref)
        anets = [
            n for n in sorted(afp.nets)
            if n and not n.startswith("unconnected-(") and not is_ground_net(n) and not is_power_net(n)
        ]
        # Group identical 2-pin passives attached to distinct signal pins of this precision analog IC
        by_sig_sig: dict[tuple[str, str, str], list[str]] = {}
        for anet in anets:
            for pref in sig_net_refs.get(anet, ()):
                if pref == aref:
                    continue
                pfp = board.fp(pref)
                if pfp.prefix in ("R", "C") and len(pfp.pads) == 2:
                    key = (pfp.prefix, (pfp.value or "").strip().lower(), pfp.lib_id)
                    if pref not in by_sig_sig.setdefault(key, []):
                        by_sig_sig[key].append(pref)
        for _key, prefs in sorted(by_sig_sig.items()):
            if len(prefs) == 2:
                _add_matched_pair(prefs[0], prefs[1], aref, 3.0, 5.0)
        # Multi-stage analog AFE chain: analog IC A -> 2-pin series passive -> analog IC B
        for anet in anets:
            for pref in sig_net_refs.get(anet, ()):
                if pref == aref:
                    continue
                pfp = board.fp(pref)
                if pfp.prefix != "R" or len(pfp.pads) != 2:
                    continue
                for n2 in sorted(pfp.nets):
                    if not n2 or n2 == anet or is_ground_net(n2) or is_power_net(n2):
                        continue
                    for bref in sig_net_refs.get(n2, ()):
                        if bref in (aref, pref) or bref not in analog_refs_auto or bref <= aref:
                            continue
                        _add_chain([aref, pref, bref], 2.5, False)

    # 5. Soft IC Fanout Corridor FrontZones (1.65 mm outward per perimeter non-GND IC signal pin)
    half_w = max(0.16, (track_w + clr) * 0.5)
    front_len = 1.65
    front_w = 9.0
    for ic_i in ic_indices:
        ic_fp = board.footprints[ic_i]
        # Map each pin index of ic_i back to its net
        for net_n in sorted(ic_fp.nets):
            if not net_n or is_ground_net(net_n):
                continue
            exempt = sorted({pb.pins[k][0] for k in pin_of.get(net_n, []) if pb.pins[k][0] != ic_i})
            for _pnum, pidx in part_pins.get((ic_fp.ref, net_n), []):
                norm = ic_pin_normals.get(pidx)
                if norm is None:
                    continue
                _, lx, ly = pb.pins[pidx]
                nx, ny = norm
                if nx > 0.5:
                    rect = (lx + 0.15, ly - half_w, lx + front_len, ly + half_w)
                elif nx < -0.5:
                    rect = (lx - front_len, ly - half_w, lx - 0.15, ly + half_w)
                elif ny > 0.5:
                    rect = (lx - half_w, ly + 0.15, lx + half_w, ly + front_len)
                else:
                    rect = (lx - half_w, ly - front_len, lx + half_w, ly - 0.15)
                pb.front_zones.append((ic_i, rect[0], rect[1], rect[2], rect[3], exempt, front_w))


def build(board: Board, *, side_policy: str = "expert", intent: dict | None = None,
          floorplan: bool = False, reserve: bool | None = None,
          inflations: dict[str, float] | None = None,
          fixed_override: dict[str, str] | None = None,
          precision_terms: bool | None = None,
          sa_flags: dict | None = None,
          room_plan=None) -> PlaceProblem:
    from .mechanical import access_geometry

    fixed = dict(fixed_override) if fixed_override is not None else fixed_parts(board, intent)
    sides = assign_sides(board, side_policy, fixed, intent=intent)
    planes = zone_nets(board)
    pb = PlaceProblem(board=board, refs=[fp.ref for fp in board.footprints], fixed=fixed, sides=sides)
    pin_of: dict[str, list[int]] = {}
    part_pins: dict[tuple[str, str], list[tuple[str, int]]] = {}
    # Compute per-part HV courtyard inflation so movable HV components maintain >= netclass/DRU pad clearance.
    from pathlib import Path

    from ..route import dru as dru_mod

    src_path = (board.source or {}).get("path")
    dru_path = Path(src_path).with_suffix(".kicad_dru") if src_path else None
    nc_clearances = dru_mod.extract_netclass_clearances(dru_path, board)
    net_to_nc = {n.name: n.netclass for n in board.nets}
    nc_by_name = {nc.name: float(nc.clearance or 0.0) for nc in board.netclasses}
    default_nc_clr = max(nc_by_name.get("Default", 0.0), float(board.rules.get("min_clearance") or 0.0), 0.15)
    hv_inflations: dict[str, float] = {}
    for fp in board.footprints:
        if fp.ref in fixed:
            continue
        fp_ncs = {net_to_nc[p.net] for p in fp.pads if p.net and p.net in net_to_nc}
        if not fp_ncs:
            continue
        dru_clr = max((nc_clearances.get((nc, nc), 0.0) for nc in fp_ncs), default=0.0) if nc_clearances else 0.0
        nc_clr = max((nc_by_name.get(nc, 0.0) for nc in fp_ncs), default=0.0)
        eff_clr = max(dru_clr, nc_clr)
        if eff_clr >= 1.2:
            hv_inflations[fp.ref] = min(1.15, max(0.5 * eff_clr, eff_clr - 0.45))
        elif eff_clr > max(default_nc_clr + 0.05, 0.40):
            # Mid-voltage netclasses (e.g. 48V=0.60mm, 100V=0.80mm): standard IPC courtyards
            # provide ~0.25mm margin per side (~0.50mm pad-to-pad); add shortfall + safety margin.
            hv_inflations[fp.ref] = min(0.85, max(0.0, eff_clr - 0.42))
    if hv_inflations:
        merged_inf = dict(inflations or {})
        for r, v in hv_inflations.items():
            merged_inf[r] = max(merged_inf.get(r, 0.0), v)
        inflations = merged_inf

    pad_margin_mm = max(0.08, default_nc_clr + 0.04)
    boxes_by_idx = [local_box(fp, pad_margin_mm=pad_margin_mm) for fp in board.footprints]
    boxes = {fp.ref: boxes_by_idx[i] for i, fp in enumerate(board.footprints)}
    mechanics = (intent or {}).get("mechanical", {})
    edge_clear = float(board.rules.get("copper_edge_clearance") or 0.0)
    silk_clear = float(board.rules.get("silk_clearance") or 0.0)
    two_sided = "F" in sides.values() and "B" in sides.values()
    lmap = copper_layer_map(board)
    if (floorplan if reserve is None else reserve) and intent:
        pb.exits = escape.select_reservations(escape.envelopes(board, intent, boxes))
    if room_plan is not None and getattr(room_plan, "ic_aprons", None):
        merged_ap = dict(inflations or {})
        for r_ap, v_ap in room_plan.ic_aprons.items():
            if r_ap not in pb.exits and r_ap not in fixed:
                merged_ap[r_ap] = max(merged_ap.get(r_ap, 0.0), float(v_ap))
        inflations = merged_ap
    for i, fp in enumerate(board.footprints):
        is_fixed = fp.ref in fixed
        part_side = fp.side if is_fixed else sides[fp.ref]
        flip = part_side != fp.side
        x0, y0, x1, y1 = boxes_by_idx[i]
        subs = local_sub_boxes(fp)
        access = (mechanics.get(fp.ref) or {}).get("value", {}).get("access") if is_fixed else None
        if fp.ref in pb.exits:
            x0, y0, x1, y1 = escape.reserved_box((x0, y0, x1, y1), pb.exits[fp.ref])
            subs = []
        if access:
            access_box = access_geometry(replace(fp, x=0.0, y=0.0, rotation=0.0), access).bounds
            subs = (subs or [(x0, y0, x1, y1)]) + [access_box]
            x0, y0, x1, y1 = box_union((x0, y0, x1, y1), access_box)
        if not is_fixed and fp.silk_local_mm is not None and silk_clear > 0.0 and not fp.courtyard.holes:
            # Protect footprint-owned F.SilkS/B.SilkS graphic strokes (e.g. SOD-882, TSSOP, HTSSOP
            # outlines that overhang F.CrtYd) so SA enforces board silk_clearance natively.
            sp = 0.5 * silk_clear + 0.03
            sx0, sy0, sx1, sy1 = fp.silk_local_mm
            nx0 = min(x0, max(x0 - 0.45, sx0 - sp))
            ny0 = min(y0, max(y0 - 0.45, sy0 - sp))
            nx1 = max(x1, min(x1 + 0.45, sx1 + sp))
            ny1 = max(y1, min(y1 + 0.45, sy1 + sp))
            if (nx0, ny0, nx1, ny1) != (x0, y0, x1, y1):
                x0, y0, x1, y1 = nx0, ny0, nx1, ny1
                subs = []
        if not is_fixed and inflations:
            pad_inf = float(inflations.get(fp.ref, 0.0))
            if pad_inf > 0.0:
                x0, y0, x1, y1 = x0 - pad_inf, y0 - pad_inf, x1 + pad_inf, y1 + pad_inf
                subs = [(sx0 - pad_inf, sy0 - pad_inf, sx1 + pad_inf, sy1 + pad_inf) for sx0, sy0, sx1, sy1 in subs]
        ox0, oy0, ox1, oy1 = (x0, y0, x1, y1) if is_fixed else _pad_outline_box(fp, (x0, y0, x1, y1), edge_clear)
        bx_obs0, by_obs0, bx_obs1, by_obs1 = (x0, y0, x1, y1) if is_fixed else _local_body_box(fp, (x0, y0, x1, y1))
        if flip:  # the footprint frame mirrors in y when the part changes side (KiCad left-right flip)
            y0, y1 = -y1, -y0
            oy0, oy1 = -oy1, -oy0
            by_obs0, by_obs1 = -by_obs1, -by_obs0
            subs = [(sx0, -sy1, sx1, -sy0) for sx0, sy0, sx1, sy1 in subs]
        on_grid = abs(fp.rotation / 90.0 - round(fp.rotation / 90.0)) < 1e-6
        if is_fixed and not on_grid:
            # a fixed part at an odd angle keeps its true courtyard through its world bounding box
            if access:
                subs = [rotated_box(rect, (0.0, 0.0), fp.rotation) for rect in subs]
                x0, y0, x1, y1 = rotated_box((x0, y0, x1, y1), (0.0, 0.0), fp.rotation)
            elif fp.ref in pb.exits:
                x0, y0, x1, y1 = rotated_box((x0, y0, x1, y1), (0.0, 0.0), fp.rotation)
            elif subs:
                subs = [rotated_box((sx0, sy0, sx1, sy1), (0.0, 0.0), fp.rotation) for sx0, sy0, sx1, sy1 in subs]
                shape = courtyard_polygon(fp)
                if shape is not None:
                    bx0, by0, bx1, by1 = shape.bounds
                    x0, y0, x1, y1 = bx0 - fp.x, by0 - fp.y, bx1 - fp.x, by1 - fp.y
            else:
                shape = courtyard_polygon(fp)
                if shape is not None:
                    bx0, by0, bx1, by1 = shape.bounds
                    x0, y0, x1, y1 = bx0 - fp.x, by0 - fp.y, bx1 - fp.x, by1 - fp.y
                else:
                    x0 = y0 = x1 = y1 = 0.0
            ox0, oy0, ox1, oy1 = x0, y0, x1, y1
            bx_obs0, by_obs0, bx_obs1, by_obs1 = x0, y0, x1, y1
            r = 0
        else:
            r = _quarter(fp.rotation) if on_grid else 0
        pb.parts.append((x0, y0, x1, y1, 0 if part_side == "F" else 1, is_fixed, not is_fixed,
                         fp.x, fp.y, r))
        pb.sub_rects.append(subs)
        pb.cavity_eligible.append(not access and is_shield_cavity_eligible(fp))
        pb.outline_locals.append((ox0, oy0, ox1, oy1))
        pb.obstacle_locals.append((bx_obs0, by_obs0, bx_obs1, by_obs1))
        opp_margin = max(0.20, float(board.rules.get("min_clearance") or 0.15) + 0.08)
        pb.opp_locals.append(
            _opp_th_box(fp, lmap, opp_margin, flip=flip) if (two_sided and not is_fixed) else None
        )
        for pad in fp.pads:
            if not pad.net:
                continue
            lx, ly = pad.local
            if flip:
                ly = -ly
            if is_fixed and not on_grid:  # express the pin in the world-axis frame used above
                wx, wy = fp.pad_world(pad)
                lx, ly = wx - fp.x, wy - fp.y
            pin_of.setdefault(pad.net, []).append(len(pb.pins))
            part_pins.setdefault((fp.ref, pad.net), []).append((str(pad.number), len(pb.pins)))
            pb.pins.append((i, lx, ly))
    intent_nets = (intent or {}).get("nets", {})
    _NET_CLASS_MULTIPLIER = {
        "SENSITIVE_ANALOG": 2.5,
        "POWER_HIGH_CURRENT": 2.2,
        "SW_NODE": 2.2,
        "DIFF_PAIR": 1.5,
        "RF": 1.5,
        "CLOCK": 1.5,
    }
    for net, pins in sorted(pin_of.items()):
        if len(pins) < 2 or is_ground_net(net):
            continue
        plane = net in planes
        cls_claim = intent_nets.get(net, {}).get("class")
        net_cls = (cls_claim or {}).get("value") or "GENERAL"
        mult = _NET_CLASS_MULTIPLIER.get(net_cls, 1.0)
        # Honor authoritative/hard net classes even when floorplan=False; honor motif classes when floorplan=True.
        apply_mult = mult > 1.0 and (floorplan or model.is_hard(cls_claim))
        w = WEIGHT_PLANE_NET if plane else ((mult * WEIGHT_SIGNAL) if apply_mult else WEIGHT_SIGNAL)
        pb.nets.append((pins, w, not plane))
        pb.net_names.append(net)
    parts = (intent or {}).get("parts", {})
    ref_to_idx = {ref: idx for idx, ref in enumerate(pb.refs)}
    use_precision = floorplan if precision_terms is None else bool(precision_terms)
    decap_pin_assign = assign_identical_decaps(board, intent)
    _ALWAYS_ACTIVE_ROLES = frozenset({"decap", "esd"})
    _CRYSTAL_ROLES = frozenset({"crystal", "crystal_load_cap", "crystal_aux"})
    for ref, part in sorted(parts.items()):
        role, claim = part.get("role"), part.get("target")
        if model.is_uncertain(role) or not claim:
            continue
        kind = role["value"]
        if kind not in _ALWAYS_ACTIVE_ROLES and not (
            (floorplan and kind in LOCAL_BLOCK_ROLES) or ((floorplan or reserve) and kind in _CRYSTAL_ROLES)
        ):
            continue
        target = claim["value"]
        net, target_ref = target.get("net"), target.get("ref")
        if ref not in boxes:
            continue
        if not target_ref:
            candidates = [c for c in (target.get("candidates") or ()) if c != ref and c in boxes]
            has_non_connector = any(((parts.get(c, {}).get("role") or {}).get("value")) != "connector"
                                    for c in candidates)
            if (kind == "decap" and net and not is_ground_net(net) and CANDIDATE_DECAP_AFFINITY_WEIGHT > 0
                    and candidates and has_non_connector and float(claim.get("confidence", 0.0)) > 0):
                source = part_pins.get((ref, net), [])
                pins = [index for cand in candidates for _, index in part_pins.get((cand, net), [])]
                if len(source) == 1 and pins:
                    pb.affinities.append(([source[0][1], *pins], CANDIDATE_DECAP_AFFINITY_WEIGHT))
            continue
        if model.is_uncertain(claim) or target_ref == ref or target_ref not in boxes:
            continue
        numbers = set(target.get("pins") or [])
        if kind == "decap" and ref in decap_pin_assign:
            numbers = {decap_pin_assign[ref]}
        shared = {net} if net else board.fp(ref).nets & board.fp(target_ref).nets
        if kind == "decap" and not net:
            continue
        for common_net in sorted(shared):
            if is_ground_net(common_net):
                continue
            source = part_pins.get((ref, common_net), [])
            pins = [index for number, index in part_pins.get((target_ref, common_net), [])
                    if not numbers or number in numbers]
            if len(source) == 1 and pins:
                if kind in ("decap", "crystal", "crystal_load_cap", "crystal_aux"):
                    aff_w = DECAP_AFFINITY_WEIGHT
                elif kind == "esd":
                    # IEC 61000-4-2: anchor ESD protection tightly to its protected connector pin.
                    aff_w = 5.0 * LOCAL_BLOCK_WEIGHT
                else:
                    aff_w = LOCAL_BLOCK_WEIGHT
                pb.affinities.append(([source[0][1], *pins], aff_w))
                pb.local_block_links += kind != "decap"
                # Inline Connector -> ESD -> IC pull: mild directional bias so ESD sits between connector and IC
                # without ever being dragged far away from the connector pin.
                if floorplan and kind == "esd":
                    ic_pins = [
                        pi for pi in pin_of.get(common_net, [])
                        if pb.refs[pb.pins[pi][0]] not in (ref, target_ref)
                        and ((parts.get(pb.refs[pb.pins[pi][0]], {}).get("role") or {}).get("value")) in (
                            "ic", "converter_ic", "linear_regulator", "power_switch",
                        )
                    ]
                    if ic_pins:
                        pb.affinities.append(([source[0][1], *ic_pins], 0.15 * LOCAL_BLOCK_WEIGHT))
    # Feranec connector-entry linear signal-flow gradient:
    # Connector -> Direct Protection/ESD -> Series Input Filter R/L -> 1-hop Clamp Diode -> IC.
    # Keeps edge protection and input filters in an orderly entry corridor instead of piling onto IC bodies.
    fixed_connectors = [
        fp for fp in board.footprints
        if fp.ref in fixed and (
            ((parts.get(fp.ref, {}).get("role") or {}).get("value")) == "connector"
            or fp.prefix in ("J", "P", "CN", "CON", "X")
        )
    ]
    if floorplan and fixed_connectors:
        conn_net_pins: dict[str, list[int]] = {}
        for cfp in fixed_connectors:
            for pad in cfp.pads:
                if pad.net and not is_power_net(pad.net) and pad.net not in planes:
                    c_pins = [idx for _, idx in part_pins.get((cfp.ref, pad.net), [])]
                    if c_pins:
                        conn_net_pins.setdefault(pad.net, []).extend(c_pins)
        if conn_net_pins:
            series_filtered_nets: dict[str, tuple[list[int], list[int]]] = {}
            for fp in board.footprints:
                if fp.ref in fixed or len(fp.pads) != 2:
                    continue
                fp_role = ((parts.get(fp.ref, {}).get("role") or {}).get("value")) or ""
                if fp_role == "decap":
                    continue
                sig_pads = [p for p in fp.pads if p.net and not is_power_net(p.net) and p.net not in planes]
                if len(sig_pads) == 2 and fp.prefix in ("R", "FB", "L"):
                    n0, n1 = sig_pads[0].net, sig_pads[1].net
                    if n0 in conn_net_pins and n1 not in conn_net_pins:
                        src_p = [idx for _, idx in part_pins.get((fp.ref, n0), [])]
                        dst_p = [idx for _, idx in part_pins.get((fp.ref, n1), [])]
                        if src_p:
                            pb.affinities.append(([src_p[0], *conn_net_pins[n0]], 0.8 * LOCAL_BLOCK_WEIGHT))
                        if dst_p:
                            series_filtered_nets[n1] = (dst_p, conn_net_pins[n0])
                    elif n1 in conn_net_pins and n0 not in conn_net_pins:
                        src_p = [idx for _, idx in part_pins.get((fp.ref, n1), [])]
                        dst_p = [idx for _, idx in part_pins.get((fp.ref, n0), [])]
                        if src_p:
                            pb.affinities.append(([src_p[0], *conn_net_pins[n1]], 0.8 * LOCAL_BLOCK_WEIGHT))
                        if dst_p:
                            series_filtered_nets[n0] = (dst_p, conn_net_pins[n1])
                elif fp_role != "esd" and fp.prefix in ("D", "TVS", "ESD", "DZ") and len(sig_pads) == 1:
                    snet = sig_pads[0].net
                    if snet in conn_net_pins:
                        src_p = [idx for _, idx in part_pins.get((fp.ref, snet), [])]
                        if src_p:
                            pb.affinities.append(([src_p[0], *conn_net_pins[snet]], 4.0 * LOCAL_BLOCK_WEIGHT))
            # 1-hop clamp diodes downstream of series input filter resistors: pull into the entry filter band.
            if series_filtered_nets:
                for fp in board.footprints:
                    if fp.ref in fixed or len(fp.pads) != 2 or fp.prefix not in ("D", "TVS", "ESD", "DZ"):
                        continue
                    sig_pads = [p for p in fp.pads if p.net and not is_power_net(p.net) and p.net not in planes]
                    rail_pads = [p for p in fp.pads if p.net and (is_power_net(p.net) or p.net in planes)]
                    if len(sig_pads) == 1 and len(rail_pads) == 1 and sig_pads[0].net in series_filtered_nets:
                        snet = sig_pads[0].net
                        src_p = [idx for _, idx in part_pins.get((fp.ref, snet), [])]
                        res_pins, c_pins = series_filtered_nets[snet]
                        if src_p:
                            pb.affinities.append(([src_p[0], *res_pins], 1.1 * LOCAL_BLOCK_WEIGHT))
                            pb.affinities.append(([src_p[0], *c_pins], 0.45 * LOCAL_BLOCK_WEIGHT))
    # First-principles galvanic isolation & HV clearance repulsions from .kicad_dru + netclasses.
    part_ncs: list[set[str]] = [
        {net_to_nc[p.net] for p in fp.pads if p.net and p.net in net_to_nc}
        for fp in board.footprints
    ]

    def _pair_iso_mm(ncs_a: set[str], ncs_b: set[str]) -> float:
        best = 0.0
        for a in ncs_a:
            for b in ncs_b:
                if a == b:
                    continue
                k = (a, b) if a <= b else (b, a)
                v = nc_clearances.get(k, 0.0)
                best = max(best, v)
        return best

    # Parts spanning mutually isolated netclasses (e.g. flyback transformer, optocoupler, digital isolator)
    # are galvanic bridges and must not act as single-domain sheet anchors or self-repel.
    bridge_idxs: set[int] = {
        idx for idx, ncs in enumerate(part_ncs) if _pair_iso_mm(ncs, ncs) >= 2.0
    }
    if nc_clearances:
        n_fp = len(board.footprints)
        for i in range(n_fp):
            if i in bridge_idxs or not part_ncs[i]:
                continue
            for j in range(i + 1, n_fp):
                if j in bridge_idxs or not part_ncs[j]:
                    continue
                if pb.parts[i][5] and pb.parts[j][5]:
                    continue
                iso_mm = _pair_iso_mm(part_ncs[i], part_ncs[j])
                if iso_mm >= 2.0:
                    pb.repulsions.append((i, j, iso_mm + 0.4, 35.0))
                else:
                    shared_hv = max(
                        (nc_clearances.get((a, a), 0.0) for a in (part_ncs[i] & part_ncs[j])),
                        default=0.0,
                    )
                    hv_clr = max(iso_mm, shared_hv)
                    if hv_clr >= 1.2 and board.footprints[i].nets != board.footprints[j].nets:
                        pb.repulsions.append((i, j, hv_clr + 0.25, 10.0))

    if floorplan:
        # FB/COMP vs SW inductor repulsion (matches Hartley lint fb_near_sw / fb_under_inductor).
        conv_inductors: dict[str, list[int]] = {}
        conv_controls: dict[str, list[int]] = {}
        for ref, part in sorted(parts.items()):
            rval = ((part.get("role") or {}).get("value")) or ""
            tref = ((part.get("target") or {}).get("value") or {}).get("ref")
            if tref and ref in ref_to_idx:
                if rval == "converter_inductor":
                    conv_inductors.setdefault(tref, []).append(ref_to_idx[ref])
                elif rval == "converter_control":
                    conv_controls.setdefault(tref, []).append(ref_to_idx[ref])
        for conv_ref, ctrl_idxs in sorted(conv_controls.items()):
            for ci in ctrl_idxs:
                for li in conv_inductors.get(conv_ref, ()):
                    if ci != li:
                        pb.repulsions.append((ci, li, 3.0, 4.0))
        # Precision instrumentation thermal & switching-noise repulsion:
        # keep precision analog/metrology ICs (ADC, DAC, VREF, INA, OPAMP) away from hot/noisy
        # power components (transformers, offline switchers, bridge rectifiers, >=1W power resistors)
        # to minimize Seebeck thermal-EMF drift (3-40 uV/C) across solder joints.
        from ..eval.emc_safety import classify_instrumentation_thermal_parts

        analog_refs, hot_power_refs = classify_instrumentation_thermal_parts(board, intent)
        # Do not inject a 10 mm thermal wall between parts explicitly coupled by Kelvin/pin_affinities
        # (e.g. a 4-terminal current-sense shunt and its own sense amplifier).
        pin_aff_ref_pairs: set[tuple[str, str]] = set()
        for pac in (intent or {}).get("pin_affinities") or ():
            if model.is_uncertain(pac):
                continue
            pv = pac.get("value") or {}
            pa_s, pb_s = str(pv.get("pin_a") or ""), str(pv.get("pin_b") or "")
            if "." in pa_s and "." in pb_s:
                ra, rb = pa_s.split(".", 1)[0], pb_s.split(".", 1)[0]
                pin_aff_ref_pairs.add((min(ra, rb), max(ra, rb)))
        if analog_refs and hot_power_refs and board.board_area_mm2 and board.board_area_mm2 >= 2500.0:
            existing_max_mm: dict[tuple[int, int], float] = {}
            for a, b, d_mm, _w in pb.repulsions:
                pk = (min(a, b), max(a, b))
                existing_max_mm[pk] = max(existing_max_mm.get(pk, 0.0), float(d_mm))
            for aref in sorted(analog_refs):
                ai = ref_to_idx.get(aref)
                if ai is None:
                    continue
                for href in sorted(hot_power_refs):
                    hi = ref_to_idx.get(href)
                    if hi is None or hi == ai:
                        continue
                    if (min(aref, href), max(aref, href)) in pin_aff_ref_pairs:
                        continue
                    if pb.parts[ai][5] and pb.parts[hi][5]:
                        continue
                    pair_key = (min(ai, hi), max(ai, hi))
                    if existing_max_mm.get(pair_key, 0.0) < 10.0:
                        pb.repulsions.append((ai, hi, 10.0, 3.0))
                        existing_max_mm[pair_key] = 10.0
        # Build disjoint movable same-side clusters for atomic Rust SA translate/rotate moves.
        used_in_cluster: set[int] = set()
        for bclaim in (intent or {}).get("blocks", []):
            if model.is_uncertain(bclaim):
                continue
            bval = bclaim.get("value") or {}
            anchor_ref = bval.get("anchor")
            if not anchor_ref or anchor_ref not in ref_to_idx:
                continue
            ai = ref_to_idx[anchor_ref]
            if pb.parts[ai][5] or ai in used_in_cluster:
                continue
            a_side = pb.parts[ai][4]
            members = [
                ref_to_idx[m] for m in bval.get("members", [])
                if m in ref_to_idx and m != anchor_ref
                and not pb.parts[ref_to_idx[m]][5]
                and pb.parts[ref_to_idx[m]][4] == a_side
                and ref_to_idx[m] not in used_in_cluster
            ]
            if 1 <= len(members) <= 10:
                cl = [ai, *members]
                pb.clusters.append(cl)
                used_in_cluster.update(cl)
        sheets_map: dict[str, list[Footprint]] = {}
        for fp in board.footprints:
            sh = fp.sheet.strip("/") if fp.sheet else ""
            if sh:
                sheets_map.setdefault(sh, []).append(fp)
        if len(sheets_map) >= 2:
            # Pick the pin closest to each footprint's centroid (0, 0) to avoid artificial rotational torque.
            center_pin: dict[str, int] = {}
            best_d2: dict[str, float] = {}
            for pin_idx, (part_idx, lx, ly) in enumerate(pb.pins):
                ref_i = pb.refs[part_idx]
                d2 = lx * lx + ly * ly
                if ref_i not in best_d2 or d2 < best_d2[ref_i]:
                    best_d2[ref_i] = d2
                    center_pin[ref_i] = pin_idx
            for _sheet_name, members in sorted(sheets_map.items()):
                anchors = sorted(
                    (
                        fp for fp in members
                        if fp.ref in center_pin
                        and len(fp.pads) >= 4
                        and ref_to_idx[fp.ref] not in bridge_idxs
                    ),
                    key=lambda f: (-len(f.pads), f.ref),
                )
                if not anchors:
                    continue
                anchor = anchors[0]
                anchor_idx = ref_to_idx[anchor.ref]
                anchor_pin = center_pin[anchor.ref]
                for fp in members:
                    if fp.ref == anchor.ref or fp.ref in fixed or fp.ref not in center_pin:
                        continue
                    fp_idx = ref_to_idx[fp.ref]
                    if fp_idx in bridge_idxs or _pair_iso_mm(part_ncs[fp_idx], part_ncs[anchor_idx]) >= 2.0:
                        continue
                    role_v = ((parts.get(fp.ref, {}).get("role") or {}).get("value")) or ""
                    if role_v in ("decap", "test_point", "mechanical"):
                        continue
                    pb.affinities.append(([center_pin[fp.ref], anchor_pin], SHEET_COHESION_WEIGHT))
                    pb.sheet_cohesion_links += 1
    if intent:
        intent = model.canonical(intent)
    # Inject Bounded Freedom custom_repulsions & custom_affinities unconditionally (never shrinking safety walls)
    if (intent or {}).get("custom_repulsions"):
        rep_max_mm: dict[tuple[int, int], float] = {}
        for a, b, d_mm, _w in pb.repulsions:
            pk = (min(a, b), max(a, b))
            rep_max_mm[pk] = max(rep_max_mm.get(pk, 0.0), float(d_mm))
        for rc in intent.get("custom_repulsions", []):
            if model.is_uncertain(rc):
                continue
            rval = rc.get("value") or {}
            min_mm = float(rval.get("min_mm", 0.0))
            weight = float(rval.get("weight", 6.0))
            if not model.is_hard(rc):
                weight *= 0.5
            for ra in rval.get("refs_a", ()):
                ia = ref_to_idx.get(ra)
                if ia is None:
                    continue
                for rb in rval.get("refs_b", ()):
                    ib = ref_to_idx.get(rb)
                    if ib is None or ia == ib or (pb.parts[ia][5] and pb.parts[ib][5]):
                        continue
                    pair_key = (min(ia, ib), max(ia, ib))
                    if rep_max_mm.get(pair_key, 0.0) < min_mm:
                        pb.repulsions.append((ia, ib, min_mm, weight))
                        rep_max_mm[pair_key] = min_mm
    if (intent or {}).get("custom_affinities"):
        aff_center_pin: dict[str, int] = {}
        aff_best_d2: dict[str, float] = {}
        for pin_idx, (part_idx, lx, ly) in enumerate(pb.pins):
            ref_i = pb.refs[part_idx]
            d2 = lx * lx + ly * ly
            if ref_i not in aff_best_d2 or d2 < aff_best_d2[ref_i]:
                aff_best_d2[ref_i] = d2
                aff_center_pin[ref_i] = pin_idx
        for ac in intent.get("custom_affinities", []):
            if model.is_uncertain(ac):
                continue
            aval = ac.get("value") or {}
            w_aff = float(aval.get("weight", 3.0))
            if not model.is_hard(ac):
                w_aff *= 0.5
            refs_b = [rb for rb in aval.get("refs_b", ()) if rb in aff_center_pin]
            if not refs_b:
                continue
            for ra in aval.get("refs_a", ()):
                if ra not in aff_center_pin:
                    continue
                # If ra and rb share direct non-ground signal nets, pull those exact pins so
                # orientation aligns naturally; fall back to center pins otherwise.
                bound_shared = False
                fa = board.fp(ra)
                for rb in refs_b:
                    if rb == ra:
                        continue
                    shared_sig = sorted(n for n in (fa.nets & board.fp(rb).nets) if n and not is_ground_net(n))
                    if 1 <= len(shared_sig) <= 4:
                        per_net_w = w_aff / len(shared_sig)
                        for sn in shared_sig:
                            pa_list = [idx for _num, idx in part_pins.get((ra, sn), ())]
                            pb_list = [idx for _num, idx in part_pins.get((rb, sn), ())]
                            if pa_list and pb_list:
                                pb.affinities.append(([pa_list[0], *pb_list], per_net_w))
                                bound_shared = True
                if not bound_shared:
                    pins_b = [aff_center_pin[rb] for rb in refs_b if rb != ra]
                    if pins_b:
                        pb.affinities.append(([aff_center_pin[ra], *pins_b], w_aff))
    if (intent or {}).get("pin_affinities"):
        # Build exact (ref, pad_number) -> pb.pins index lookup (including un-netted pads if needed)
        exact_pad_pin: dict[tuple[str, str], int] = {}
        for (pref, _pnet), plist in part_pins.items():
            for pnum, pidx in plist:
                exact_pad_pin.setdefault((pref, str(pnum)), pidx)
        for pac in intent.get("pin_affinities", []):
            if model.is_uncertain(pac):
                continue
            pval = pac.get("value") or {}
            pa_s = str(pval.get("pin_a") or "")
            pb_s = str(pval.get("pin_b") or "")
            if "." not in pa_s or "." not in pb_s:
                continue
            ra, pna = pa_s.split(".", 1)
            rb, pnb = pb_s.split(".", 1)
            idx_a = exact_pad_pin.get((ra, pna))
            idx_b = exact_pad_pin.get((rb, pnb))
            if idx_a is None or idx_b is None or idx_a == idx_b:
                continue
            w_pa = float(pval.get("weight", 4.0))
            if not model.is_hard(pac):
                w_pa *= 0.5
            pb.affinities.append(([idx_a, idx_b], w_pa))
    for o in board.outline:
        pb.outers.append([tuple(p) for p in o.outer])
        pb.holes += [[tuple(p) for p in h] for h in o.holes]
    two_sided = "F" in sides.values() and "B" in sides.values()
    pb.holes.extend(placement_obstacle_holes(board, set(fixed), two_sided))
    pb.side_obstacles = side_obstacle_rects(board, set(fixed))
    if side_policy == "auto_bga_backside":
        pb.side_obstacles.extend(_bga_backside_via_obstacles(board, sides))
    # 3D enclosure height ceilings from optional intent['height_zones'] + parts.<ref>.height_mm
    parts_meta_h = (intent or {}).get("parts") or {}
    pb.part_heights = [
        float(hc.get("value") or 0.0)
        if (hc := (parts_meta_h.get(fp.ref) or {}).get("height_mm")) and not model.is_uncertain(hc)
        else 0.0
        for fp in board.footprints
    ]
    for hz_claim in (intent or {}).get("height_zones") or ():
        if model.is_uncertain(hz_claim):
            continue
        hzv = hz_claim.get("value") or {}
        poly_pts = hzv.get("polygon") or ()
        if len(poly_pts) < 3:
            continue
        xs_h = [float(pt[0]) for pt in poly_pts]
        ys_h = [float(pt[1]) for pt in poly_pts]
        side_str = hzv.get("side") or "F"
        sc_h = 0 if side_str == "F" else (1 if side_str == "B" else 2)
        pb.height_zones.append((min(xs_h), min(ys_h), max(xs_h), max(ys_h), sc_h, float(hzv.get("max_height_mm", 0.0))))
    # Build unified physical package-size regularity groups (mixing R/C/L/FB and small signal D
    # of matching body size on the same side, plus a dedicated indicator LED bar group).
    exempt_crit_reg = bool(resolve_sa_flags(sa_flags)["exempt_critical_reg_groups"])

    def _reg_group_key(fp: Footprint, side_str: str) -> tuple[str, str] | None:
        if exempt_crit_reg:
            role_v = ((parts_meta_h.get(fp.ref) or {}).get("role") or {}).get("value")
            if role_v in CRITICAL_REG_EXEMPT_ROLES:
                return None
        lib_val = f"{fp.lib_id} {fp.value}".lower()
        if fp.prefix in ("D", "LED", "LD") and len(fp.pads) <= 4 and ("led" in lib_val or fp.prefix in ("LED", "LD")):
            return ("led_bar", side_str)
        has_th = any(p.kind == "thru_hole" for p in fp.pads)
        lx0, ly0, lx1, ly1 = local_box(fp)
        long_mm = max(lx1 - lx0, ly1 - ly0)
        if fp.prefix in PASSIVE_PREFIXES and len(fp.pads) <= 3:
            if has_th:
                bucket = "tht_s" if long_mm <= 7.0 else ("tht_m" if long_mm <= 13.0 else "tht_l")
            elif long_mm <= 1.85:
                bucket = "smd_micro"
            elif long_mm <= 3.15:
                bucket = "smd_0603"
            elif long_mm <= 4.30:
                bucket = "smd_0805"
            elif long_mm <= 6.20:
                bucket = "smd_1206"
            else:
                bucket = "smd_large"
            return (bucket, side_str)
        if fp.prefix == "D" and len(fp.pads) <= 3:
            if any(tok in lib_val for tok in ("tvs", "smb", "smc", "sma", "smf", "to-", "d2pak", "dpak", "bridge")):
                return None
            if has_th and long_mm <= 13.0:
                return ("tht_s" if long_mm <= 7.0 else "tht_m", side_str)
            if not has_th and long_mm <= 4.30:
                return ("smd_0603" if long_mm <= 3.15 else "smd_0805", side_str)
        return None

    fp_reg_keys = [_reg_group_key(fp, sides[fp.ref]) for fp in board.footprints]
    group_counts: dict[tuple[str, str], int] = {}
    for key in fp_reg_keys:
        if key is not None:
            group_counts[key] = group_counts.get(key, 0) + 1
    group_ids: dict[tuple[str, str], int] = {}
    next_gid = 1
    for key, cnt in sorted(group_counts.items()):
        if cnt >= 2:
            group_ids[key] = next_gid
            next_gid += 1
    pb.reg_groups = [group_ids.get(key, 0) if key is not None else 0 for key in fp_reg_keys]
    pb.w_reg = 3.0 if any(pb.reg_groups) else 0.0
    # High-current power backbone affinities: pull movable power switches, shunts, and fuses
    # tightly toward their heavy power terminals so high-current outer copper trunks stay short.
    from ..route.hv_mains import infer_high_current_nets

    hc_nets = infer_high_current_nets(board, intent)
    for nname, hc_info in sorted(hc_nets.items()):
        heavy_refs = [fp.ref for fp, _pad, _pt in hc_info["heavy_pads"] if fp.ref in ref_to_idx]
        if len(heavy_refs) < 2:
            continue
        amps = float(hc_info.get("current_a") or 6.0)
        hc_w = min(14.0, max(6.0, 0.85 * amps))
        for ra, rb in itertools.combinations(heavy_refs, 2):
            ia, ib = ref_to_idx[ra], ref_to_idx[rb]
            if pb.parts[ia][5] and pb.parts[ib][5]:
                continue
            pa_list = part_pins.get((ra, nname), [])
            pb_list = part_pins.get((rb, nname), [])
            if pa_list and pb_list:
                pb.affinities.append(([pa_list[0][1], pb_list[0][1]], hc_w))

    _inject_power_w_repulsions(board, pb, intent, ref_to_idx)
    _inject_breathing_repulsions(board, pb, intent, ref_to_idx)
    _populate_split_plane_domains(board, pb, part_pins, ref_to_idx)
    pb.domain_hard = [False] * len(pb.domain_terms)
    if room_plan is not None and getattr(room_plan, "rooms", None):
        from . import rooms as rooms_mod

        r_dterms, r_dhard, r_reps = rooms_mod.compile_room_terms(room_plan, pb, ref_to_idx, intent=intent)
        pb.domain_terms.extend(r_dterms)
        pb.domain_hard.extend(r_dhard)
        if r_reps:
            existing_rep: dict[tuple[int, int], float] = {}
            for a_r, b_r, d_r, _w_r in pb.repulsions:
                pk = (min(a_r, b_r), max(a_r, b_r))
                existing_rep[pk] = max(existing_rep.get(pk, 0.0), float(d_r))
            for ia_r, ib_r, d_r, w_r in r_reps:
                pk = (min(ia_r, ib_r), max(ia_r, ib_r))
                if existing_rep.get(pk, 0.0) < d_r:
                    pb.repulsions.append((ia_r, ib_r, d_r, w_r))
                    existing_rep[pk] = d_r
    _populate_precision_terms(
        board, pb, intent, part_pins, ref_to_idx, pin_of, parts, include_auto=use_precision, sa_flags=sa_flags,
    )
    return pb


def _populate_split_plane_domains(
    board: Board,
    pb: PlaceProblem,
    part_pins: dict[tuple[str, str], list[tuple[int, int]]],
    ref_to_idx: dict[str, int],
) -> None:
    """Compile disjoint split ground-plane and partial power-plane zones into Rust ``domain_terms``."""
    from . import domains

    all_pins_by_part: dict[int, list[int]] = {}
    for pin_idx, (part_idx, _lx, _ly) in enumerate(pb.pins):
        all_pins_by_part.setdefault(part_idx, []).append(pin_idx)

    gnd_direct: dict[str, str] = {}
    gnd_inferred: dict[str, str] = {}
    gnd_zones_by_net = domains.split_ground_plane_zones(board)
    if len(gnd_zones_by_net) >= 2:
        gnd_direct, gnd_inferred, bridges = domains.classify_split_ground_parts(board, gnd_zones_by_net)
        rings_by_net: dict[str, list[list[tuple[float, float]]]] = {}
        for net, polys in gnd_zones_by_net.items():
            rings: list[list[tuple[float, float]]] = []
            for poly in polys:
                coords = [(round(float(x), 4), round(float(y), 4)) for x, y in list(poly.exterior.coords)[:-1]]
                if len(coords) >= 3:
                    rings.append(coords)
            if rings:
                rings_by_net[net] = rings
        if len(rings_by_net) >= 2:
            for fp in board.footprints:
                idx = ref_to_idx.get(fp.ref)
                if idx is None or pb.parts[idx][5]:
                    continue
                if fp.ref in gnd_direct:
                    gnet = gnd_direct[fp.ref]
                    rings = rings_by_net.get(gnet)
                    if not rings:
                        continue
                    gnd_pins = [pidx for _pad_i, pidx in part_pins.get((fp.ref, gnet), ())]
                    t_pins = all_pins_by_part.get(idx, []) if len(fp.pads) <= 4 else gnd_pins
                    pb.domain_terms.append((idx, rings, t_pins, True, 24.0))
                elif fp.ref in gnd_inferred:
                    gnet = gnd_inferred[fp.ref]
                    rings = rings_by_net.get(gnet)
                    if not rings:
                        continue
                    t_pins = all_pins_by_part.get(idx, []) if len(fp.pads) <= 4 else []
                    pb.domain_terms.append((idx, rings, t_pins, True, 14.0))
                elif fp.ref in bridges:
                    for gnet in sorted(bridges[fp.ref]):
                        rings = rings_by_net.get(gnet)
                        gnd_pins = [pidx for _pad_i, pidx in part_pins.get((fp.ref, gnet), ())]
                        if rings and gnd_pins:
                            pb.domain_terms.append((idx, rings, gnd_pins, False, 20.0))

    # Partial / split power-plane zones (e.g. In2.Cu 12V vs PSU+5V): tuned lower weight than split GND
    # so Rick Hartley ground return-path continuity always wins ties while eliminating wandering power stubs.
    pwr_zones_by_net = domains.split_power_plane_zones(board)
    if len(pwr_zones_by_net) >= 2:
        from shapely.ops import unary_union

        pwr_direct = domains.classify_split_power_parts(board, pwr_zones_by_net)
        pwr_rings: dict[str, list[list[tuple[float, float]]]] = {}
        pwr_unions = {net: unary_union(polys) for net, polys in pwr_zones_by_net.items()}
        gnd_unions = {net: unary_union(polys) for net, polys in gnd_zones_by_net.items()}
        for net, polys in pwr_zones_by_net.items():
            rings = []
            for poly in polys:
                coords = [(round(float(x), 4), round(float(y), 4)) for x, y in list(poly.exterior.coords)[:-1]]
                if len(coords) >= 3:
                    rings.append(coords)
            if rings:
                pwr_rings[net] = rings
        if len(pwr_rings) >= 2:
            for fp in board.footprints:
                idx = ref_to_idx.get(fp.ref)
                if idx is None or pb.parts[idx][5] or fp.ref not in pwr_direct:
                    continue
                pnet = pwr_direct[fp.ref]
                rings = pwr_rings.get(pnet)
                if not rings:
                    continue
                # Guard: if the part also has a split-GND assignment whose polygon is disjoint from this
                # power pour, skip the power pull so we never fight the primary GND domain constraint.
                assigned_gnd = gnd_direct.get(fp.ref) or gnd_inferred.get(fp.ref)
                if assigned_gnd and assigned_gnd in gnd_unions and pwr_unions[pnet].intersection(gnd_unions[assigned_gnd]).area < 1.0:
                    continue
                p_pins = [pidx for _pad_i, pidx in part_pins.get((fp.ref, pnet), ())]
                if not p_pins:
                    continue
                t_pins = all_pins_by_part.get(idx, []) if len(fp.pads) <= 4 else p_pins
                pb.domain_terms.append((idx, rings, t_pins, len(fp.pads) <= 4, 11.0))


def rust_problem(pb: PlaceProblem, *, w_hpwl: float = 1.0, w_cross: float = 2.0, gap: float = GAP_MM,
                 w_reg: float | None = None):
    try:
        from placer_core import PlacementProblem
    except ImportError as error:
        raise ImportError(
            "placer_core Rust extension is not built; the placement solver "
            "requires it. Build it with `maturin develop --release` in "
            "crates/placer-core (or `pip install ./crates/placer-core`)."
        ) from error

    eff_gap = gap
    silk_clr = float(pb.board.rules.get("silk_clearance") or 0.0)
    board_area = float(pb.board.board_area_mm2 or 0.0)
    cy_area = sum(fp.courtyard_area for fp in pb.board.footprints)
    if silk_clr >= 0.08 and board_area > 0.0:
        util = cy_area / board_area
        if util < 0.35:
            eff_gap = max(eff_gap, silk_clr + 0.12, 0.20)
        elif util < 0.50:
            eff_gap = max(eff_gap, silk_clr + 0.06, 0.14)
        elif util < 0.65:
            eff_gap = max(eff_gap, min(0.10, silk_clr))
    args = (pb.parts, pb.pins, pb.nets, pb.outers, pb.holes, eff_gap, w_hpwl, w_cross)
    kwargs: dict = {}
    if pb.affinities:
        kwargs["affinities"] = pb.affinities
    if any(pb.sub_rects):
        kwargs["sub_rects"] = pb.sub_rects
        if pb.cavity_eligible:
            kwargs["cavity_eligible"] = pb.cavity_eligible
    if pb.clusters:
        kwargs["clusters"] = pb.clusters
    if pb.repulsions:
        kwargs["repulsions"] = pb.repulsions
    if pb.outline_locals:
        kwargs["outline_locals"] = pb.outline_locals
    if pb.obstacle_locals:
        kwargs["obstacle_locals"] = pb.obstacle_locals
    if any(pb.opp_locals):
        kwargs["opp_locals"] = pb.opp_locals
    if pb.side_obstacles:
        kwargs["side_obstacles"] = pb.side_obstacles
    eff_w_reg = pb.w_reg if w_reg is None else w_reg
    if eff_w_reg > 0.0 and any(pb.reg_groups):
        kwargs["reg_groups"] = pb.reg_groups
        kwargs["w_reg"] = eff_w_reg
    if any(pb.reg_axis_exempt):
        kwargs["reg_axis_exempt"] = pb.reg_axis_exempt
    if pb.polarity_terms:
        kwargs["polarity_terms"] = pb.polarity_terms
    if pb.chain_terms:
        kwargs["chain_terms"] = pb.chain_terms
    if pb.matched_pairs:
        kwargs["matched_pairs"] = pb.matched_pairs
    if pb.front_zones:
        kwargs["front_zones"] = pb.front_zones
        kwargs["front_blockers"] = pb.front_blockers
        if abs(float(pb.front_ic_mutual_scale) - 1.0) > 1e-12:
            kwargs["front_ic_mutual_scale"] = float(pb.front_ic_mutual_scale)
    if pb.via_gap_terms:
        kwargs["via_gap_terms"] = pb.via_gap_terms
        if pb.via_gap_3site:
            kwargs["via_gap_3site"] = True
    if pb.height_zones and any(h > 0.0 for h in pb.part_heights):
        kwargs["part_heights"] = pb.part_heights
        kwargs["height_zones"] = pb.height_zones
    if pb.domain_terms:
        kwargs["domain_terms"] = pb.domain_terms
        if pb.domain_hard and any(pb.domain_hard):
            kwargs["domain_hard"] = pb.domain_hard
    return PlacementProblem(*args, **kwargs)


def apply(pb: PlaceProblem, poses: list[tuple[float, float, int]]) -> Board:
    """A copy of the board with the solved poses (rotation in degrees, side from S2b)."""
    out = pb.board.copy()
    layer_flip = {layer.canonical: other.canonical for layer, other in zip(
        out.copper_layers, reversed(out.copper_layers), strict=True)}
    layer_flip.update({"F.Cu": "B.Cu", "B.Cu": "F.Cu"})
    for fp, (x, y, r), part in zip(out.footprints, poses, pb.parts, strict=True):
        if part[5]:
            continue  # fixed parts keep their exact pose, odd angles included
        fp.x, fp.y, fp.rotation = round(x, 4), round(y, 4), float(r * 90 % 360)
        if fp.side != pb.sides[fp.ref]:
            for pad in fp.pads:
                pad.local = (pad.local[0], -pad.local[1])
                pad.rotation = -pad.rotation
                pad.layers = tuple(layer_flip.get(layer, layer) for layer in pad.layers)
            fp.courtyard.polygons = [[(x, -y) for x, y in ring] for ring in fp.courtyard.polygons]
            fp.courtyard.holes = [[[(x, -y) for x, y in hole] for hole in poly_holes] for poly_holes in fp.courtyard.holes]
            if fp.silk_local_mm is not None:
                sx0, sy0, sx1, sy1 = fp.silk_local_mm
                fp.silk_local_mm = (sx0, -sy1, sx1, -sy0)
        fp.side = pb.sides[fp.ref]
    return out


# --------------------------------------------------------------------------
# Python reference of the core cost (parity tests and the speed gate)
# --------------------------------------------------------------------------
def _rot90(x: float, y: float, r: int) -> tuple[float, float]:
    return ((x, y), (y, -x), (-x, -y), (-y, x))[r & 3]


def reference_cost(pb: PlaceProblem, poses: list[tuple[float, float, int]], *, w_hpwl: float = 1.0,
                   w_cross: float = 2.0) -> dict[str, float]:
    from ..eval.metrics import mst_edges
    from ..geometry import segments_cross

    def xy(pin: int) -> tuple[float, float]:
        part, lx, ly = pb.pins[pin]
        x, y, r = poses[part]
        dx, dy = _rot90(lx, ly, r)
        return x + dx, y + dy

    hpwl = 0.0
    edges: list[tuple[tuple[float, float], tuple[float, float], int]] = []
    for n, (pins, weight, crossing) in enumerate(pb.nets):
        pts = [xy(p) for p in pins]
        hpwl += weight * ((max(p[0] for p in pts) - min(p[0] for p in pts))
                          + (max(p[1] for p in pts) - min(p[1] for p in pts)))
        if crossing and 2 <= len(pins) <= 16:
            edges += [(a, b, n) for a, b in mst_edges(pts) if a != b]
    for pins, weight in pb.affinities:
        origin = xy(pins[0])
        hpwl += weight * min(math.dist(origin, xy(index)) for index in pins[1:])
    crossings = sum(1 for i in range(len(edges)) for j in range(i + 1, len(edges))
                    if edges[i][2] != edges[j][2] and segments_cross(edges[i][0], edges[i][1], edges[j][0], edges[j][1]))
    return {"hpwl": hpwl, "crossings": float(crossings), "total": w_hpwl * hpwl + w_cross * crossings}


def board_diag(pb: PlaceProblem) -> float:
    xs = [p[0] for ring in pb.outers for p in ring]
    ys = [p[1] for ring in pb.outers for p in ring]
    return math.hypot(max(xs) - min(xs), max(ys) - min(ys)) if xs else 50.0


