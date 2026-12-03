# SPDX-License-Identifier: MIT
"""First-principles galvanic isolation domain decomposition for multi-domain PCBs.

When a board contains full-layer isolation moat rule areas (``keepout.pads`` or
``keepout.footprints``) that partition the board outline into two or more
disjoint physical regions (e.g. Primary / Secondary, or Primary / OUT / IN),
each movable component is mapped deterministically to its unique physical region
by propagating region ownership from fixed anchor pads (connectors, isolation
bridges) across the netlist graph.

Solving each disjoint region with its exact boundary polygon prevents movable
components from ever crossing an isolation barrier during S3 analytical
placement, S4 legalization, or S5 annealing.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from ..eval import legality
from ..ir import Board, Footprint, Outline, is_ground_net, is_power_net

MIN_REGION_AREA_MM2 = 40.0
MIN_SPLIT_PLANE_AREA_MM2 = 25.0


def _iter_polys(geom) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    if hasattr(geom, "geoms"):
        out: list[Polygon] = []
        for g in geom.geoms:
            out.extend(_iter_polys(g))
        return out
    return []


def decompose_isolated_domains(
    board: Board,
    fixed: set[str],
) -> list[tuple[Polygon, set[str]]] | None:
    """Partition ``board`` into disjoint moat-separated regions and their movable refs.

    Returns ``None`` if the board does not split into >= 2 substantial regions
    or if any movable component cannot be uniquely assigned to one region.
    """
    bpoly = legality.board_polygon(board)
    if bpoly is None or bpoly.is_empty:
        return None
    lmap = legality.copper_layer_map(board)
    moat_polys: list[Polygon] = []
    for ra in board.rule_areas:
        ko = ra.get("keepout") or {}
        if not (ko.get("pads") or ko.get("footprints")):
            continue
        layers = {lmap.get(lname, lname) for lname in (ra.get("layers") or ())}
        if "F.Cu" not in layers:
            continue
        for ring in ra.get("polygons") or ():
            if len(ring) >= 3:
                p = Polygon(ring)
                p = p if p.is_valid else p.buffer(0)
                if not p.is_empty and p.area > 1.0:
                    moat_polys.append(p)
    if not moat_polys:
        return None

    rem = bpoly.difference(unary_union(moat_polys))
    regions = [p for p in _iter_polys(rem) if p.area >= MIN_REGION_AREA_MM2]
    if len(regions) < 2:
        return None
    regions.sort(key=lambda p: (round(p.bounds[0], 2), round(p.bounds[1], 2)))
    buffered = [r.buffer(0.6) for r in regions]

    # Seed net -> region(s) from fixed footprints' pads (connectors, isolation bridges)
    net_regions: dict[str, set[int]] = defaultdict(set)
    for fp in board.footprints:
        if fp.ref not in fixed:
            continue
        for pad, (wx, wy) in fp.pads_world():
            if not pad.net:
                continue
            pt = Point(wx, wy)
            hits = [k for k, rb in enumerate(buffered) if rb.contains(pt)]
            if len(hits) == 1:
                net_regions[pad.net].add(hits[0])

    # Propagate unique region ownership across movable footprints via BFS
    movable = [fp for fp in board.footprints if fp.ref not in fixed]
    if not movable:
        return None
    part_region: dict[str, int] = {}
    changed = True
    while changed:
        changed = False
        for fp in movable:
            if fp.ref in part_region:
                continue
            cand: set[int] = set()
            for net in fp.nets:
                regs = net_regions.get(net)
                if regs and len(regs) == 1:
                    cand.update(regs)
            if len(cand) == 1:
                reg_k = next(iter(cand))
                part_region[fp.ref] = reg_k
                changed = True
                for net in fp.nets:
                    net_regions[net].add(reg_k)

    # Fallback: any movable part still unassigned (e.g. unrouted/mechanical) uses its current region
    for fp in movable:
        if fp.ref in part_region:
            continue
        pt = Point(fp.x, fp.y)
        hits = [k for k, rb in enumerate(buffered) if rb.contains(pt)]
        if len(hits) == 1:
            part_region[fp.ref] = hits[0]
        else:
            return None

    grouped: list[set[str]] = [set() for _ in regions]
    for ref, k in part_region.items():
        grouped[k].add(ref)
    if sum(1 for g in grouped if g) < 2:
        return None
    return [(regions[k], grouped[k]) for k in range(len(regions)) if grouped[k]]


def make_domain_subboard(
    board: Board,
    region: Polygon,
    fixed: set[str],
    domain_movable: set[str],
    intent: dict | None = None,
) -> tuple[Board, dict | None]:
    """Create a sub-board restricted to ``region`` containing fixed anchors + ``domain_movable``."""
    keep_refs = fixed | domain_movable
    sub = board.copy()
    sub.footprints = [fp for fp in sub.footprints if fp.ref in keep_refs]
    sub.reindex()
    outer_ring = [(round(float(x), 4), round(float(y), 4)) for x, y in list(region.exterior.coords)[:-1]]
    hole_rings = [
        [(round(float(x), 4), round(float(y), 4)) for x, y in list(h.coords)[:-1]]
        for h in region.interiors
    ]
    sub.outline = [Outline(outer=outer_ring, holes=hole_rings)]
    sub.board_area_mm2 = float(region.area)
    # Keep only rule areas that intersect this region (skip the moat polygons already carved into sub.outline)
    sub.rule_areas = [
        ra for ra in sub.rule_areas
        if not ((ra.get("keepout") or {}).get("pads") or (ra.get("keepout") or {}).get("footprints"))
    ]
    if intent is None:
        return sub, None
    sub_intent = dict(intent)
    sub_intent["parts"] = {r: v for r, v in (intent.get("parts") or {}).items() if r in keep_refs}
    sub_blocks = []
    for blk in intent.get("blocks") or ():
        val = (blk.get("value") or {}) if isinstance(blk, dict) else {}
        anchor = val.get("anchor")
        members = [m for m in (val.get("members") or ()) if m in keep_refs]
        if anchor in keep_refs and len(members) >= 2:
            nb = dict(blk)
            nv = dict(val)
            nv["members"] = members
            nb["value"] = nv
            sub_blocks.append(nb)
    sub_intent["blocks"] = sub_blocks
    return sub, sub_intent


def split_ground_plane_zones(board: Board) -> dict[str, list[Polygon]]:
    """Detect disjoint split ground-plane polygons (e.g. AGND/DGND/PGND) on a reference layer.

    Returns ``{ground_net: [Polygon, ...]}`` when a single copper reference layer carries
    ``>= 2`` distinct, physically separated ground-net copper pours (each covering ``< 85%``
    of the board area and ``>= 25 mm^2``); otherwise returns ``{}``.
    """
    board_area = float(board.board_area_mm2 or 0.0)
    if board_area <= 0.0:
        bpoly = legality.board_polygon(board)
        board_area = float(bpoly.area) if bpoly is not None and not bpoly.is_empty else 0.0
    if board_area <= 0.0 or not board.zones:
        return {}

    lmap = legality.copper_layer_map(board)
    per_layer: dict[str, dict[str, list[Polygon]]] = defaultdict(lambda: defaultdict(list))
    for z in board.zones:
        net = z.get("net")
        if not net or not is_ground_net(net):
            continue
        outline = z.get("outline") or ()
        if not outline:
            continue
        polys: list[Polygon] = []
        for ring in outline:
            if len(ring) >= 3:
                p = Polygon(ring)
                p = p if p.is_valid else p.buffer(0)
                for sub in _iter_polys(p):
                    if sub.area >= MIN_SPLIT_PLANE_AREA_MM2:
                        polys.append(sub)
        if not polys:
            continue
        for lname in z.get("layers") or ():
            canon = lmap.get(lname, lname)
            per_layer[canon][net].extend(polys)

    best_score: tuple[int, float] = (-1, -1.0)
    best_layer_zones: dict[str, list[Polygon]] = {}
    for canon, by_net in sorted(per_layer.items()):
        if len(by_net) < 2:
            continue
        merged_nets: dict[str, Polygon] = {}
        net_polys: dict[str, list[Polygon]] = {}
        for net, ps in by_net.items():
            u = unary_union(ps)
            subs = [s for s in _iter_polys(u) if s.area >= MIN_SPLIT_PLANE_AREA_MM2]
            area = sum(s.area for s in subs)
            if subs and area < 0.85 * board_area:
                merged_nets[net] = u
                net_polys[net] = subs
        if len(merged_nets) < 2:
            continue
        # Verify distinct ground pours are physically separated rather than overlapping duplicates
        nets_list = sorted(merged_nets)
        disjoint_ok = True
        for i in range(len(nets_list)):
            for j in range(i + 1, len(nets_list)):
                pa = merged_nets[nets_list[i]]
                pb = merged_nets[nets_list[j]]
                min_a = min(pa.area, pb.area)
                if min_a > 0.0 and pa.intersection(pb).area >= 0.15 * min_a:
                    disjoint_ok = False
                    break
            if not disjoint_ok:
                break
        if not disjoint_ok:
            continue
        is_internal = 1 if canon not in ("F.Cu", "B.Cu") else 0
        total_area = sum(p.area for p in merged_nets.values())
        score = (is_internal, total_area)
        if score > best_score:
            best_score = score
            best_layer_zones = net_polys
    return best_layer_zones


def split_power_plane_zones(board: Board) -> dict[str, list[Polygon]]:
    """Detect disjoint or priority-nested partial power-plane zones (e.g. 12V / PSU+5V / 3V3) on a power layer.

    Handles KiCad zone priority subtraction (higher-priority power islands carve out of lower-priority
    pours on the same copper layer) so partial power planes on internal layers (e.g. ``In2.Cu``)
    pull their powered components cleanly over their pour.
    """
    board_area = float(board.board_area_mm2 or 0.0)
    if board_area <= 0.0:
        bpoly = legality.board_polygon(board)
        board_area = float(bpoly.area) if bpoly is not None and not bpoly.is_empty else 0.0
    if board_area <= 0.0 or not board.zones:
        return {}

    lmap = legality.copper_layer_map(board)
    # Collect (priority, net, [Polygon]) per copper layer for non-ground power zones
    per_layer: dict[str, list[tuple[int, str, list[Polygon]]]] = defaultdict(list)
    for z in board.zones:
        net = z.get("net")
        if not net or is_ground_net(net):
            continue
        outline = z.get("outline") or ()
        if not outline:
            continue
        polys: list[Polygon] = []
        for ring in outline:
            if len(ring) >= 3:
                p = Polygon(ring)
                p = p if p.is_valid else p.buffer(0)
                for sub in _iter_polys(p):
                    if sub.area >= MIN_SPLIT_PLANE_AREA_MM2:
                        polys.append(sub)
        if not polys:
            continue
        prio = int(z.get("priority") or 0)
        for lname in z.get("layers") or ():
            canon = lmap.get(lname, lname)
            # Internal layer copper pours are split power planes regardless of net naming
            # (e.g. PSU+5V, 12V, VBUS_SYS); outer pours require power-net evidence.
            if canon in ("F.Cu", "B.Cu") and not is_power_net(net):
                continue
            per_layer[canon].append((prio, net, polys))

    best_score: tuple[int, float] = (-1, -1.0)
    best_zones: dict[str, list[Polygon]] = {}
    for canon, items in sorted(per_layer.items()):
        nets_here = {net for _, net, _ in items}
        if len(nets_here) < 2:
            continue
        # Subtract strictly higher-priority zones on the same layer (KiCad fill precedence)
        effective_by_net: dict[str, list[Polygon]] = defaultdict(list)
        for prio, net, ps in items:
            higher = [
                hp
                for hprio, hnet, hps in items
                if hprio > prio and hnet != net
                for hp in hps
            ]
            u = unary_union(ps)
            if higher:
                u = u.difference(unary_union(higher))
            for sub in _iter_polys(u):
                if sub.area >= MIN_SPLIT_PLANE_AREA_MM2:
                    effective_by_net[net].append(sub)
        if len(effective_by_net) < 2:
            continue
        merged: dict[str, Polygon] = {}
        net_polys: dict[str, list[Polygon]] = {}
        for net, ps in effective_by_net.items():
            u = unary_union(ps)
            subs = [s for s in _iter_polys(u) if s.area >= MIN_SPLIT_PLANE_AREA_MM2]
            area = sum(s.area for s in subs)
            if subs and area < 0.92 * board_area:
                merged[net] = u
                net_polys[net] = subs
        if len(merged) < 2:
            continue
        nets_list = sorted(merged)
        disjoint_ok = True
        for i in range(len(nets_list)):
            for j in range(i + 1, len(nets_list)):
                pa = merged[nets_list[i]]
                pb = merged[nets_list[j]]
                min_a = min(pa.area, pb.area)
                if min_a > 0.0 and pa.intersection(pb).area >= 0.15 * min_a:
                    disjoint_ok = False
                    break
            if not disjoint_ok:
                break
        if not disjoint_ok:
            continue
        is_internal = 1 if canon not in ("F.Cu", "B.Cu") else 0
        total_area = sum(p.area for p in merged.values())
        score = (is_internal, total_area)
        if score > best_score:
            best_score = score
            best_zones = net_polys
    return best_zones


def classify_split_power_parts(
    board: Board,
    zones_by_net: dict[str, list[Polygon]],
) -> dict[str, str]:
    """Map footprints touching exactly ONE split power-plane net to that pour."""
    if len(zones_by_net) < 2:
        return {}
    pwr_set = set(zones_by_net)
    direct: dict[str, str] = {}
    for fp in board.footprints:
        touched = {p.net for p in fp.pads if p.net in pwr_set}
        if len(touched) == 1:
            direct[fp.ref] = next(iter(touched))
    return direct


def classify_split_ground_parts(
    board: Board,
    zones_by_net: dict[str, list[Polygon]],
) -> tuple[dict[str, str], dict[str, str], dict[str, set[str]]]:
    """Map footprints to split ground domains: ``(direct_single, inferred_signal_single, bridges)``.

    - ``direct_single[ref]``: footprint has ground pins touching exactly ONE split ground net.
    - ``bridges[ref]``: footprint directly spans ``>= 2`` split ground nets (e.g. NetTie, isolator).
    - ``inferred_signal_single[ref]``: footprint has NO direct split-ground pin, yet all its
      connected non-bridge signal neighbors belong to the SAME single split ground domain
      (up to 2 hops), preventing analog/digital signal passives from crossing the plane split.
    """
    if len(zones_by_net) < 2:
        return {}, {}, {}
    gnd_set = set(zones_by_net)
    direct: dict[str, str] = {}
    bridges: dict[str, set[str]] = {}
    for fp in board.footprints:
        touched = {p.net for p in fp.pads if p.net in gnd_set}
        if len(touched) == 1:
            direct[fp.ref] = next(iter(touched))
        elif len(touched) >= 2:
            bridges[fp.ref] = touched

    # Propagate single-domain membership to pure signal-only parts (e.g. feedback/filter R/C)
    # whose non-power signal nets connect exclusively to parts in ONE split ground domain.
    net_refs: dict[str, set[str]] = defaultdict(set)
    for fp in board.footprints:
        for p in fp.pads:
            if p.net and not p.net.startswith("unconnected-(") and not is_power_net(p.net) and p.net not in gnd_set:
                net_refs[p.net].add(fp.ref)

    assigned = dict(direct)
    inferred: dict[str, str] = {}
    for _hop in range(2):
        added: dict[str, str] = {}
        for fp in board.footprints:
            if fp.ref in assigned or fp.ref in bridges:
                continue
            sig_nets = {
                p.net for p in fp.pads
                if p.net and not p.net.startswith("unconnected-(")
                and not is_power_net(p.net) and p.net not in gnd_set
            }
            if not sig_nets:
                continue
            neighbor_domains: set[str] = set()
            touches_bridge = False
            for sn in sig_nets:
                for other_ref in net_refs.get(sn, ()):
                    if other_ref == fp.ref:
                        continue
                    if other_ref in bridges:
                        touches_bridge = True
                        continue
                    if other_ref in assigned:
                        neighbor_domains.add(assigned[other_ref])
            if len(neighbor_domains) == 1 and not touches_bridge:
                added[fp.ref] = next(iter(neighbor_domains))
        if not added:
            break
        assigned.update(added)
        inferred.update(added)
    return direct, inferred, bridges


def split_plane_ref_regions(board: Board, fixed: set[str]) -> dict[str, Polygon] | None:
    """Return ``{ref: split_ground_polygon}`` for single-domain movable parts currently inside their plane."""
    zones_by_net = split_ground_plane_zones(board)
    if len(zones_by_net) < 2:
        return None
    direct, inferred, _bridges = classify_split_ground_parts(board, zones_by_net)
    single = {**direct, **inferred}
    if not single:
        return None
    unions = {net: unary_union(ps).buffer(0.25) for net, ps in zones_by_net.items()}
    out: dict[str, Polygon] = {}
    for fp in board.footprints:
        if fp.ref in fixed or fp.ref not in single:
            continue
        reg = unions[single[fp.ref]]
        # Only lock parts that are already seated in their split plane so post-SA refinement
        # cannot drag them across the plane split (while never blocking recovery if already outside).
        if reg.covers(Point(fp.x, fp.y)) and all(reg.covers(Point(wx, wy)) for _p, (wx, wy) in fp.pads_world()):
            out[fp.ref] = reg
    return out or None


def ref_regions(board: Board, fixed: set[str]) -> dict[str, Polygon] | None:
    """Return ``{ref: region_polygon}`` for movable parts on a moat-split or split-ground board, else ``None``."""
    doms = decompose_isolated_domains(board, fixed)
    if doms:
        out: dict[str, Polygon] = {}
        for reg, refs in doms:
            for ref in refs:
                out[ref] = reg
        return out
    return split_plane_ref_regions(board, fixed)


def footprints_in_domains(fps: Iterable[Footprint], regions: dict[str, Polygon] | None) -> bool:
    """Return True if every footprint (and all of its pads) remains inside its assigned domain."""
    if not regions:
        return True
    for fp in fps:
        reg = regions.get(fp.ref)
        if reg is None:
            continue
        if not reg.covers(Point(fp.x, fp.y)):
            return False
        for _pad, (wx, wy) in fp.pads_world():
            if not reg.covers(Point(wx, wy)):
                return False
    return True


def make_clearance_guard(board: Board) -> Callable[[Board, Iterable[Footprint]], bool] | None:
    """Return a fast pad-to-pad HV/isolation clearance predicate from ``.kicad_dru`` + netclasses."""
    from ..route import dru as dru_mod

    src_path = (board.source or {}).get("path")
    dru_path = Path(src_path).with_suffix(".kicad_dru") if src_path else None
    nc_clearances = dict(dru_mod.extract_netclass_clearances(dru_path, board) or {})
    nc_by_name = {nc.name: float(nc.clearance or 0.0) for nc in board.netclasses}
    default_clr = max(nc_by_name.get("Default", 0.0), float(board.rules.get("min_clearance") or 0.0), 0.15)
    elevated_ncs = {name: clr for name, clr in nc_by_name.items() if clr > max(default_clr + 0.05, 0.40)}
    if not nc_clearances and not elevated_ncs:
        return None
    net_to_nc = {n.name: n.netclass for n in board.nets}
    guarded_ncs = {nc for pair in nc_clearances for nc in pair} | set(elevated_ncs)

    def _pair_req(nca: str, ncb: str) -> float:
        key = (nca, ncb) if nca <= ncb else (ncb, nca)
        return max(
            nc_clearances.get(key, 0.0),
            elevated_ncs.get(nca, 0.0),
            elevated_ncs.get(ncb, 0.0),
        )

    def _pad_radius(pad) -> float:
        return 0.5 * max(float(pad.size[0]), float(pad.size[1]))

    def _ok(board_state: Board, moved_fps: Iterable[Footprint]) -> bool:
        moved_list = list(moved_fps)
        for fp in moved_list:
            fp_pads = [
                (pad, pt, net_to_nc.get(pad.net, "Default"), _pad_radius(pad))
                for pad, pt in fp.pads_world()
                if pad.net
            ]
            if not fp_pads:
                continue
            for other in board_state.footprints:
                if other is fp:
                    continue
                if fp.side != other.side and not fp.is_through_hole and not other.is_through_hole:
                    continue
                for pad_a, (ax, ay), nca, ra in fp_pads:
                    for pad_b, (bx, by) in other.pads_world():
                        if not pad_b.net or pad_b.net == pad_a.net:
                            continue
                        ncb = net_to_nc.get(pad_b.net, "Default")
                        if nca not in guarded_ncs and ncb not in guarded_ncs:
                            continue
                        req = _pair_req(nca, ncb)
                        if req <= 0.0:
                            continue
                        rb = _pad_radius(pad_b)
                        if math.hypot(ax - bx, ay - by) - (ra + rb) < req + 0.02:
                            return False
        return True

    return _ok
