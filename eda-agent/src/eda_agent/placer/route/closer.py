# SPDX-License-Identifier: MIT
"""DRC-gated Rust TiledGridRouter final-mile straggler closer for route_check.

Activates only when a small number of unconnected ratlines remain after Freerouting
with zero router-caused DRC violations. Builds a 50 um tiled obstacle field in
``placer_core.TiledGridRouter``, routes island-to-island paths using local min-track-width
neckdown and free pad exit, appends copper via ``macro_proof.apply_instance(..., strip='none')``,
and accepts strictly under native KiCad DRC + zone/pose/layer-rule parity gates (with
per-net surgical drop if a single candidate net trips DRC).
"""

from __future__ import annotations

import math
import re
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

from shapely.geometry import Point, Polygon

from .. import quality
from ..eval.legality import board_polygon, rule_area_rects
from ..io.kicad import read_board
from ..ir import Board, is_ground_net, is_power_net, plane_zone_layers
from ..macro import Instance, MTrack, MVia
from . import drc
from .copper import pad_layers

_PROJECT_SIDECARS = (".kicad_pro", ".kicad_dru")

_NET_IN_DESC = re.compile(r"\[([^\]]+)\]")
_LAYER_IN_DESC = re.compile(r"\bon\s+([A-Za-z0-9._-]+)")
_TWO_LAYER_RETURN_RULES = frozenset({"two_layer_return_gap", "reference_split_crossing"})
_MIN_POUR_POLY_AREA_MM2 = 0.25


def _pad_drill_max(drill: Any) -> float:
    """Return max drill dimension in mm for scalar or oval/slotted (dx, dy) pad drills."""
    if not drill:
        return 0.0
    if isinstance(drill, (tuple, list)):
        vals = [float(v) for v in drill if v is not None]
        return max(vals) if vals else 0.0
    return float(drill)


def _extract_unconnected_pairs(drc_result: dict) -> list[tuple[str, tuple[float, float], tuple[float, float]]]:
    """Extract (net_name, pt_a, pt_b) tuples from KiCad DRC unconnected_items."""
    out: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for entry in drc_result.get("unconnected_items", ()):
        items = entry.get("items") or []
        if len(items) < 2:
            continue
        p0 = items[0].get("pos") or {}
        p1 = items[1].get("pos") or {}
        if "x" not in p0 or "y" not in p0 or "x" not in p1 or "y" not in p1:
            continue
        net_name = ""
        for it in items:
            m = _NET_IN_DESC.search(str(it.get("description") or ""))
            if m and m.group(1):
                net_name = m.group(1).strip()
                break
        if not net_name:
            continue
        out.append((net_name, (float(p0["x"]), float(p0["y"])), (float(p1["x"]), float(p1["y"]))))
    return out


def _item_layer_idx(
    desc: str,
    by_canon: dict[str, str],
    layer_to_idx: dict[str, int],
) -> int | None:
    """Parse canonical copper layer index from a KiCad DRC item description, if present."""
    m = _LAYER_IN_DESC.search(desc or "")
    if not m:
        return None
    raw = m.group(1).rstrip(",;.")
    canon = by_canon.get(raw, raw)
    return layer_to_idx.get(canon)


def _extract_unconnected_entries(
    drc_result: dict,
    by_canon: dict[str, str],
    layer_to_idx: dict[str, int],
) -> list[tuple[str, tuple[float, float], tuple[float, float], int | None, int | None]]:
    """Extract (net_name, pt_a, pt_b, hint_li_a, hint_li_b) tuples from KiCad DRC unconnected_items."""
    out: list[tuple[str, tuple[float, float], tuple[float, float], int | None, int | None]] = []
    for entry in drc_result.get("unconnected_items", ()):
        items = entry.get("items") or []
        if len(items) < 2:
            continue
        p0 = items[0].get("pos") or {}
        p1 = items[1].get("pos") or {}
        if "x" not in p0 or "y" not in p0 or "x" not in p1 or "y" not in p1:
            continue
        net_name = ""
        for it in items:
            m = _NET_IN_DESC.search(str(it.get("description") or ""))
            if m and m.group(1):
                net_name = m.group(1).strip()
                break
        if not net_name:
            continue
        li_a = _item_layer_idx(str(items[0].get("description") or ""), by_canon, layer_to_idx)
        li_b = _item_layer_idx(str(items[1].get("description") or ""), by_canon, layer_to_idx)
        out.append((net_name, (float(p0["x"]), float(p0["y"])), (float(p1["x"]), float(p1["y"])), li_a, li_b))
    return out


def _extract_two_layer_pour_polygons(
    board: Board,
    ordered_layers: list[str],
    layer_to_idx: dict[str, int],
    by_canon: dict[str, str],
) -> dict[tuple[str, int], list[Polygon]]:
    """Return individual connected filled power/GND pour polygons keyed strictly by (exact_net, layer_idx).

    Active ONLY on 2-layer boards (where ``plane_zone_layers`` is empty because no inner layers exist).
    Dead isolated fill islands (``row["island"] == True``) are ignored, and exact net-name keying
    prevents ever bridging distinct ground domains (e.g. ``GND`` vs ``GNDA``).
    """
    if len(ordered_layers) != 2:
        return {}
    out: dict[tuple[str, int], list[Polygon]] = defaultdict(list)
    for z in board.zones:
        znet = str(z.get("net") or "")
        if not znet or not (is_power_net(znet) or is_ground_net(znet)):
            continue
        fill_geom = z.get("fill_geometry")
        if not isinstance(fill_geom, dict):
            continue
        for lname, rows in fill_geom.items():
            canon = by_canon.get(lname, lname)
            li = layer_to_idx.get(canon)
            if li is None:
                continue
            for row in rows or ():
                if row.get("island"):
                    continue
                outer = row.get("outer") or ()
                if len(outer) < 3:
                    continue
                poly = Polygon(outer, row.get("holes") or [])
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if poly.is_empty:
                    continue
                pieces = (
                    [poly] if poly.geom_type == "Polygon"
                    else [g for g in getattr(poly, "geoms", ()) if g.geom_type == "Polygon"]
                )
                for p in pieces:
                    if not p.is_empty and p.area >= _MIN_POUR_POLY_AREA_MM2:
                        out[(znet, li)].append(p)
    return dict(out)


def _island_touches_pour(
    island: list[tuple[float, float, int]],
    poly: Polygon,
    layer_idx: int,
    *,
    tol_mm: float = 0.35,
) -> bool:
    """True if any node in *island* on *layer_idx* touches or lies within thermal-spoke tolerance of *poly*."""
    for x, y, li in island:
        if li == layer_idx and poly.distance(Point(x, y)) <= tol_mm:
            return True
    return False


def _seed_two_layer_pour_goals(
    net: str,
    pt_a: tuple[float, float],
    pt_b: tuple[float, float],
    isl_a: list[tuple[float, float, int]],
    isl_b: list[tuple[float, float, int]],
    outer_pour_polys: dict[tuple[str, int], list[Polygon]],
    lmask: int,
    vd: float,
    clr: float,
    to_cell: Any,
    start_map: dict[tuple[int, int, int], tuple[float, float]],
    goal_map: dict[tuple[int, int, int], tuple[float, float]],
) -> dict[int, list[Polygon]]:
    """Seed safe interior via-landing goals onto connected 2-layer filled pour polygons.

    Matches polygons strictly by exact *net* name and individual connected polygon identity:
    if *isl_b* touches pour polygon ``P`` on layer ``pli`` while *isl_a* does not, seeds goals
    inside ``P`` around *pt_a* (and symmetrically for *isl_a* around *pt_b*). Every candidate
    point must lie strictly inside ``P`` with boundary clearance ``>= 0.5 * vd + clr``.
    Returns targeted pour polygons per layer index for post-route redundant copper stripping.
    """
    safe_margin = 0.5 * vd + clr
    target_pours: dict[int, list[Polygon]] = defaultdict(list)

    def _seed_ring(anchor: tuple[float, float], poly: Polygon, pli: int, dest: dict) -> bool:
        added = False
        for rad in (0.45, 0.75, 1.1, 1.6, 2.2, 3.0, 4.0):
            for ang_deg in range(0, 360, 45):
                rad_ang = math.radians(ang_deg)
                gx = round(anchor[0] + rad * math.cos(rad_ang), 4)
                gy = round(anchor[1] + rad * math.sin(rad_ang), 4)
                gpt = Point(gx, gy)
                if poly.covers(gpt) and poly.boundary.distance(gpt) >= safe_margin:
                    ix, iy = to_cell(gx, gy)
                    dest.setdefault((ix, iy, pli), (gx, gy))
                    added = True
        return added

    for pli in (0, 1):
        if not (lmask & (1 << pli)):
            continue
        polys = outer_pour_polys.get((net, pli))
        if not polys:
            continue
        a_polys = {i for i, p in enumerate(polys) if _island_touches_pour(isl_a, p, pli)}
        b_polys = {i for i, p in enumerate(polys) if _island_touches_pour(isl_b, p, pli)}
        only_b = b_polys - a_polys
        only_a = a_polys - b_polys
        for idx in sorted(only_b):
            p = polys[idx]
            if _seed_ring(pt_a, p, pli, goal_map):
                target_pours[pli].append(p)
        for idx in sorted(only_a):
            p = polys[idx]
            if _seed_ring(pt_b, p, pli, start_map):
                target_pours[pli].append(p)

    return dict(target_pours)


def _strip_redundant_pour_tracks(
    tracks: list[MTrack],
    vias: list[MVia],
    ordered_layers: list[str],
    target_pours: dict[int, list[Polygon]],
    vd: float,
) -> list[MTrack]:
    """Remove redundant tracks fully inside a 2L filled pour polygon already hit by a new via."""
    if not tracks or not vias or not target_pours:
        return tracks
    hit_pours_by_layer: dict[str, list[Polygon]] = {}
    via_margin = 0.5 * vd
    for pli, polys in target_pours.items():
        lname = ordered_layers[pli]
        hit: list[Polygon] = []
        for p in polys:
            if any(p.covers(Point(vi.x, vi.y)) and p.boundary.distance(Point(vi.x, vi.y)) >= via_margin for vi in vias):
                hit.append(p)
        if hit:
            hit_pours_by_layer[lname] = hit
    if not hit_pours_by_layer:
        return tracks

    kept: list[MTrack] = []
    for tr in tracks:
        polys = hit_pours_by_layer.get(tr.layer)
        if polys and tr.points and any(
            all(p.covers(Point(px, py)) for px, py in tr.points) for p in polys
        ):
            continue
        kept.append(tr)
    return kept


def _two_layer_return_gap_count(board: Board, intent: dict | None) -> int:
    """Count 2-layer return-path gap/split findings via real-copper lint."""
    from ..eval import lint

    rep = lint.audit(board, intent)
    return sum(1 for f in rep.get("findings", ()) if f.get("rule") in _TWO_LAYER_RETURN_RULES)


def _net_islands(
    board: Board,
    net: str,
    ordered_layers: list[str],
    layer_to_idx: dict[str, int],
    plane_lyrs: set[str],
    outer_pour_polys: dict[tuple[str, int], list[Polygon]] | None = None,
) -> list[list[tuple[float, float, int]]]:
    """Partition existing same-net pads, track endpoints, and vias into connected islands."""
    nodes: list[tuple[float, float, int]] = []
    parent: list[int] = []

    def _add(x: float, y: float, li: int) -> int:
        idx = len(nodes)
        nodes.append((x, y, li))
        parent.append(idx)
        return idx

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    # 1. Pads (multi-layer PTH pads union all copper layers at their center).
    pad_nodes: list[tuple[float, float, float, list[int]]] = []
    for fp in board.footprints:
        for p in fp.pads:
            if p.net != net:
                continue
            px, py = fp.pad_world(p)
            lyrs = pad_layers(fp, p, ordered_layers)
            idxs = [_add(px, py, layer_to_idx[ly]) for ly in lyrs if ly in layer_to_idx]
            for k in range(1, len(idxs)):
                _union(idxs[0], idxs[k])
            if idxs:
                pad_nodes.append((px, py, 0.5 * max(p.size) + 0.08, idxs))

    # 2. Existing tracks.
    track_nodes: list[tuple[float, float, int, int]] = []
    for t in board.routing.get("tracks", ()):
        if t.get("net") != net:
            continue
        li = layer_to_idx.get(str(t.get("layer") or ""))
        if li is None:
            continue
        pts = t.get("points") or []
        if len(pts) < 2:
            continue
        ia = _add(float(pts[0][0]), float(pts[0][1]), li)
        ib = _add(float(pts[-1][0]), float(pts[-1][1]), li)
        _union(ia, ib)
        track_nodes.append((float(pts[0][0]), float(pts[0][1]), li, ia))
        track_nodes.append((float(pts[-1][0]), float(pts[-1][1]), li, ib))

    # 3. Existing vias (connect spanned layers; vias touching a plane layer connect to plane hub).
    plane_hub: dict[int, int] = {}
    via_nodes: list[tuple[float, float, float, list[int]]] = []
    for v in board.routing.get("vias", ()):
        if v.get("net") != net:
            continue
        vx, vy = float(v["x"]), float(v["y"])
        vlyrs = v.get("layers") or [ordered_layers[0], ordered_layers[-1]]
        li0 = layer_to_idx.get(vlyrs[0], 0)
        li1 = layer_to_idx.get(vlyrs[-1], len(ordered_layers) - 1)
        lo, hi = min(li0, li1), max(li0, li1)
        v_idxs = [_add(vx, vy, li) for li in range(lo, hi + 1)]
        for k in range(1, len(v_idxs)):
            _union(v_idxs[0], v_idxs[k])
        for li, ni in zip(range(lo, hi + 1), v_idxs, strict=True):
            if ordered_layers[li] in plane_lyrs:
                if li in plane_hub:
                    _union(plane_hub[li], ni)
                else:
                    plane_hub[li] = ni
        if v_idxs:
            via_nodes.append((vx, vy, 0.5 * float(v.get("diameter") or 0.5) + 0.08, v_idxs))

    # Also attach PTH pads that pierce a plane layer to that plane hub.
    for _px, _py, _r, idxs in pad_nodes:
        for ni in idxs:
            li = nodes[ni][2]
            if ordered_layers[li] in plane_lyrs:
                if li in plane_hub:
                    _union(plane_hub[li], ni)
                else:
                    plane_hub[li] = ni

    # 4. Spatial merge of touching same-layer endpoints/pads/vias.
    for tx, ty, tli, ti in track_nodes:
        for px, py, pr, pidxs in pad_nodes:
            if math.hypot(tx - px, ty - py) <= pr:
                for pi in pidxs:
                    if nodes[pi][2] == tli:
                        _union(ti, pi)
        for vx, vy, vr, vidxs in via_nodes:
            if math.hypot(tx - vx, ty - vy) <= vr:
                for vi in vidxs:
                    if nodes[vi][2] == tli:
                        _union(ti, vi)
    n_t = len(track_nodes)
    for i in range(n_t):
        x1, y1, li1, id1 = track_nodes[i]
        for j in range(i + 1, n_t):
            x2, y2, li2, id2 = track_nodes[j]
            if li1 == li2 and math.hypot(x1 - x2, y1 - y2) <= 0.08:
                _union(id1, id2)

    # 5. On 2-layer boards, union same-net nodes touching the same connected filled outer pour polygon.
    if outer_pour_polys:
        pour_hub: dict[tuple[int, int], int] = {}
        for idx, (nx_pt, ny_pt, nli) in enumerate(nodes):
            polys = outer_pour_polys.get((net, nli))
            if not polys:
                continue
            npt = Point(nx_pt, ny_pt)
            for p_idx, p in enumerate(polys):
                if p.distance(npt) <= 0.35:
                    key = (nli, p_idx)
                    if key in pour_hub:
                        _union(pour_hub[key], idx)
                    else:
                        pour_hub[key] = idx

    groups: dict[int, list[tuple[float, float, int]]] = defaultdict(list)
    for idx, nd in enumerate(nodes):
        groups[_find(idx)].append(nd)
    return list(groups.values())


def _build_tiled_router(
    board: Board,
    ordered_layers: list[str],
    layer_to_idx: dict[str, int],
    *,
    res_mm: float = 0.05,
    edge_clr: float = 0.30,
) -> tuple[Any, float, float, int, int, dict[str, int]]:
    import placer_core

    poly = board_polygon(board)
    if poly is not None:
        minx, miny, maxx, maxy = poly.bounds
    else:
        xs = [fp.x for fp in board.footprints]
        ys = [fp.y for fp in board.footprints]
        minx, maxx = min(xs) - 5.0, max(xs) + 5.0
        miny, maxy = min(ys) - 5.0, max(ys) + 5.0

    ox = round(minx - 1.0, 3)
    oy = round(miny - 1.0, 3)
    nx = max(16, math.ceil((maxx - minx + 2.0) / res_mm))
    ny = max(16, math.ceil((maxy - miny + 2.0) / res_mm))
    nl = len(ordered_layers)
    all_mask = (1 << nl) - 1

    router = placer_core.TiledGridRouter(float(ox), float(oy), float(res_mm), nx, ny, nl, 1.0)
    router.set_board_inner_bounds(
        float(minx + edge_clr),
        float(miny + edge_clr),
        float(maxx - edge_clr),
        float(maxy - edge_clr),
    )

    net_to_id: dict[str, int] = {}
    for n_obj in board.nets:
        if n_obj.name and n_obj.name not in net_to_id:
            net_to_id[n_obj.name] = len(net_to_id) + 1

    def _nid(name: str | None) -> int:
        if not name:
            return -1
        if name not in net_to_id:
            net_to_id[name] = len(net_to_id) + 1
        return net_to_id[name]

    # Insert all footprint pads + drill holes.
    for fp in board.footprints:
        for pad in fp.pads:
            lyrs = pad_layers(fp, pad, ordered_layers)
            if not lyrs and not pad.drill:
                continue
            mask = 0
            for ly in lyrs:
                if ly in layer_to_idx:
                    mask |= 1 << layer_to_idx[ly]
            px, py = fp.pad_world(pad)
            nid = _nid(pad.net)
            if mask:
                if pad.shape.lower() == "circle":
                    router.add_circle(float(px), float(py), float(0.5 * max(pad.size)), mask, nid)
                else:
                    ang_deg = (fp.rotation + pad.rotation) % 360.0
                    rem = ang_deg % 90.0
                    if min(rem, 90.0 - rem) > 1e-3 and hasattr(router, "add_oriented_rect"):
                        router.add_oriented_rect(
                            float(px), float(py), float(0.5 * pad.size[0]), float(0.5 * pad.size[1]),
                            float(ang_deg), mask, nid,
                        )
                    else:
                        ang = math.radians(ang_deg)
                        ca, sa = abs(math.cos(ang)), abs(math.sin(ang))
                        hx = 0.5 * (pad.size[0] * ca + pad.size[1] * sa)
                        hy = 0.5 * (pad.size[0] * sa + pad.size[1] * ca)
                        router.add_rect(float(px - hx), float(py - hy), float(px + hx), float(py + hy), mask, nid)
            drill_d = _pad_drill_max(pad.drill)
            if drill_d > 0.0:
                router.add_drill_hole(float(px), float(py), float(0.5 * drill_d), nid)

    # Insert all existing tracks.
    for t in board.routing.get("tracks", ()):
        li = layer_to_idx.get(str(t.get("layer") or ""))
        pts = t.get("points") or []
        if li is None or len(pts) < 2:
            continue
        hw = 0.5 * float(t.get("width") or 0.20)
        nid = _nid(t.get("net"))
        mask = 1 << li
        for k in range(len(pts) - 1):
            router.add_segment(
                float(pts[k][0]), float(pts[k][1]),
                float(pts[k + 1][0]), float(pts[k + 1][1]),
                float(hw), mask, nid,
            )

    # Insert all existing vias.
    for v in board.routing.get("vias", ()):
        vx, vy = float(v["x"]), float(v["y"])
        vr = 0.5 * float(v.get("diameter") or 0.50)
        dr = 0.5 * float(v.get("drill") or 0.25)
        vlyrs = v.get("layers") or [ordered_layers[0], ordered_layers[-1]]
        li0 = layer_to_idx.get(vlyrs[0], 0)
        li1 = layer_to_idx.get(vlyrs[-1], nl - 1)
        lo, hi = min(li0, li1), max(li0, li1)
        mask = 0
        for li in range(lo, hi + 1):
            mask |= 1 << li
        nid = _nid(v.get("net"))
        router.add_circle(float(vx), float(vy), float(vr), mask, nid)
        if dr > 0.0:
            router.add_drill_hole(float(vx), float(vy), float(dr), nid)

    # Insert explicit track/via keepout rule areas as foreign obstacles.
    for area in board.rule_areas:
        ko = area.get("keepout") or {}
        if not (ko.get("tracks") or ko.get("vias")):
            continue
        mask = 0
        for ly in area.get("layers") or ():
            if ly in layer_to_idx:
                mask |= 1 << layer_to_idx[ly]
        if not mask:
            mask = all_mask
        for rx0, ry0, rx1, ry1 in rule_area_rects(area):
            router.add_rect(float(rx0), float(ry0), float(rx1), float(ry1), mask, -1)

    return router, ox, oy, nx, ny, net_to_id


def _allowed_mask_for_net(
    board: Board,
    net: str,
    ordered_layers: list[str],
    layer_to_idx: dict[str, int],
    all_plane_layers: set[str],
    pours: dict[str, set[str]],
    intent: dict | None,
    *,
    restrict_hv_power_outer: bool,
) -> int:
    nl = len(ordered_layers)
    outer_idx = {0, nl - 1}
    allowed = set(range(nl))

    # Avoid routing foreign signal traces through dedicated solid plane layers.
    net_planes = pours.get(net, set())
    for li, lname in enumerate(ordered_layers):
        if lname in all_plane_layers and lname not in net_planes and len(allowed) > 1:
            allowed.discard(li)

    # Respect explicit intent net_layer_rules (both list and legacy per-net format).
    if intent and intent.get("net_layer_rules"):
        from ..intent import model as _intent_model

        for c in intent.get("net_layer_rules") or ():
            if not _intent_model.is_hard(c):
                continue
            val = c.get("value") or {}
            if str(val.get("net") or "") == net and val.get("allowed_layers"):
                req = {layer_to_idx[ly] for ly in val["allowed_layers"] if ly in layer_to_idx}
                if req:
                    allowed &= req
    net_meta = ((intent or {}).get("nets") or {}).get(net) or {}
    lr = (net_meta.get("layer_rule") or {}).get("value") or {}
    if isinstance(lr, dict):
        if lr.get("allowed_layers"):
            req = {layer_to_idx[ly] for ly in lr["allowed_layers"] if ly in layer_to_idx}
            if req:
                allowed &= req
        if lr.get("forbidden_layers"):
            forb = {layer_to_idx[ly] for ly in lr["forbidden_layers"] if ly in layer_to_idx}
            allowed -= forb

    # Keep HV/mains power nets on outer layers when policy is active.
    if restrict_hv_power_outer and nl >= 4:
        cls_v = str((net_meta.get("class") or {}).get("value") or "").upper()
        if cls_v in ("HIGH_VOLTAGE", "MAINS", "POWER_HIGH_CURRENT"):
            allowed &= outer_idx

    if not allowed:
        allowed = set(outer_idx)
    mask = 0
    for li in allowed:
        mask |= 1 << li
    return mask


def _path_to_copper(
    path: list[tuple[int, int, int, float]],
    net: str,
    ordered_layers: list[str],
    ox: float,
    oy: float,
    res_mm: float,
    exact_start: tuple[float, float],
    exact_goal: tuple[float, float],
    vd: float,
    vdr: float,
    min_w: float,
    outline: Polygon | None,
    edge_clr: float,
) -> tuple[list[MTrack], list[MVia]] | None:
    """Simplify Rust cell path into exact-snapped MTrack segments and MVia transitions."""
    if len(path) < 2:
        return None
    inner_poly = outline.buffer(-edge_clr) if (outline is not None and edge_clr > 0) else outline
    tracks: list[MTrack] = []
    vias: list[MVia] = []

    def _xy(ix: int, iy: int) -> tuple[float, float]:
        return (round(ox + ix * res_mm, 4), round(oy + iy * res_mm, 4))

    # Split path into same-layer runs and emit vias at layer transitions.
    runs: list[tuple[int, list[tuple[int, int, float]]]] = []
    cur_l = path[0][2]
    cur_pts: list[tuple[int, int, float]] = [(path[0][0], path[0][1], float(path[0][3]))]
    for ix, iy, il, w in path[1:]:
        if il != cur_l:
            runs.append((cur_l, cur_pts))
            vx, vy = _xy(cur_pts[-1][0], cur_pts[-1][1])
            if inner_poly is not None and not inner_poly.covers(Point(vx, vy).buffer(0.5 * vd)):
                return None
            vias.append(MVia(
                x=vx, y=vy, diameter=round(vd, 4), drill=round(vdr, 4),
                net=net, layers=(ordered_layers[0], ordered_layers[-1]), via_type="through",
            ))
            cur_l = il
            cur_pts = [(ix, iy, float(w))]
        else:
            cur_pts.append((ix, iy, float(w)))
    runs.append((cur_l, cur_pts))

    for r_idx, (li, rpts) in enumerate(runs):
        layer_name = ordered_layers[li]
        # Simplify collinear consecutive cells with matching width.
        if len(rpts) >= 2:
            seg_start = _xy(rpts[0][0], rpts[0][1])
            prev = rpts[0]
            prev_dir: tuple[int, int] | None = None
            seg_w = max(min_w, round(rpts[0][2], 3))
            for idx_p in range(1, len(rpts)):
                cur = rpts[idx_p]
                d = (cur[0] - prev[0], cur[1] - prev[1])
                cw = max(min_w, round(cur[2], 3))
                if prev_dir is not None and (d != prev_dir or abs(cw - seg_w) > 0.005):
                    seg_end = _xy(prev[0], prev[1])
                    if seg_end != seg_start:
                        tracks.append(MTrack(layer=layer_name, width=seg_w, net=net, points=[seg_start, seg_end]))
                    seg_start = seg_end
                    seg_w = cw
                elif prev_dir is None:
                    seg_w = min(seg_w, cw)
                prev_dir = d
                prev = cur
            seg_end = _xy(prev[0], prev[1])
            if seg_end != seg_start:
                tracks.append(MTrack(layer=layer_name, width=seg_w, net=net, points=[seg_start, seg_end]))

        # Snap start of first run to exact island coordinate and end of last run to exact goal coordinate.
        if r_idx == 0:
            p0 = _xy(rpts[0][0], rpts[0][1])
            sx, sy = round(exact_start[0], 4), round(exact_start[1], 4)
            if math.hypot(sx - p0[0], sy - p0[1]) > 1e-4:
                w0 = max(min_w, round(rpts[0][2], 3))
                tracks.insert(0, MTrack(layer=layer_name, width=w0, net=net, points=[(sx, sy), p0]))
        if r_idx == len(runs) - 1:
            pe = _xy(rpts[-1][0], rpts[-1][1])
            gx, gy = round(exact_goal[0], 4), round(exact_goal[1], 4)
            if math.hypot(gx - pe[0], gy - pe[1]) > 1e-4:
                we = max(min_w, round(rpts[-1][2], 3))
                tracks.append(MTrack(layer=layer_name, width=we, net=net, points=[pe, (gx, gy)]))

    if not tracks and not vias:
        return None
    return tracks, vias


def close_stragglers(
    board_path: Path,
    *,
    source_ir: Board,
    cur_drc: dict,
    cur_attr: Any,
    reference_drc: dict,
    ref_exclusions: set,
    work_dir: Path,
    intent: dict | None = None,
    dru_eff: dict[str, float] | None = None,
    restrict_hv_power_outer: bool = True,
    max_unrouted: int = 24,
    allowed_new_rule_areas: list[str] | None = None,
) -> dict[str, Any]:
    """Attempt DRC-gated final-mile closure of 1..max_unrouted straggler ratlines via Rust TiledGridRouter."""
    from ..macro_proof import apply_instance
    from .check import net_layer_rule_violations, same_pose

    pairs = _extract_unconnected_pairs(cur_drc)
    cur_unrouted = len(cur_drc.get("unconnected_items", ()))
    info: dict[str, Any] = {
        "attempted": False,
        "accepted": False,
        "unrouted_before": cur_unrouted,
        "unrouted_after": cur_unrouted,
        "routed_nets": [],
        "dropped_nets": [],
        "tracks_added": 0,
        "vias_added": 0,
    }
    if cur_unrouted <= 0 or cur_unrouted > max_unrouted or not pairs:
        return info
    if cur_attr.counts()["router_caused"] != 0:
        return info

    routed_ir = read_board(board_path, include_fill=True)
    ordered_layers = [cl.canonical for cl in sorted(routed_ir.copper_layers, key=lambda c: c.index)]
    if not ordered_layers:
        return info
    layer_to_idx = {ly: i for i, ly in enumerate(ordered_layers)}
    by_canon = {cl.name: cl.canonical for cl in routed_ir.copper_layers}
    planes = plane_zone_layers(routed_ir)
    pours: dict[str, set[str]] = {}
    plane_polys: dict[tuple[str, int], Any] = {}
    for z in routed_ir.zones:
        if z.get("net") and z.get("outline") and z.get("uuid") in planes:
            znet = str(z["net"])
            zlyrs = {by_canon.get(ly, ly) for ly in planes[z["uuid"]]}
            pours.setdefault(znet, set()).update(zlyrs)
            zpoly = Polygon(z["outline"][0], z["outline"][1:])
            for zly in zlyrs:
                if zly in layer_to_idx:
                    key = (znet, layer_to_idx[zly])
                    plane_polys[key] = plane_polys[key].union(zpoly) if key in plane_polys else zpoly
    outer_set = {ordered_layers[0], ordered_layers[-1]}
    all_plane_layers = {ly for lyrs in pours.values() for ly in lyrs} - outer_set
    is_two_layer = len(ordered_layers) == 2
    outer_pour_polys = _extract_two_layer_pour_polygons(routed_ir, ordered_layers, layer_to_idx, by_canon)
    entries = _extract_unconnected_entries(cur_drc, by_canon, layer_to_idx)

    eff = dru_eff or {}
    edge_clr = max(
        float(routed_ir.rules.get("copper_edge_clearance") or 0.0),
        float(eff.get("edge_clearance_mm") or 0.0),
        0.25,
    )
    board_min_w = max(
        float(routed_ir.rules.get("min_track_width") or 0.0),
        float(eff.get("min_track_width_mm") or 0.0),
    )
    board_min_clr = max(
        float(routed_ir.rules.get("min_clearance") or 0.0),
        float(eff.get("min_clearance_mm") or 0.0),
    )
    hole_clr = max(
        float(routed_ir.rules.get("hole_clearance") or 0.0),
        float(eff.get("hole_clearance_mm") or 0.0),
    )
    hole_to_hole = max(
        float(routed_ir.rules.get("hole_to_hole") or 0.0),
        float(eff.get("hole_to_hole_mm") or 0.0),
    )
    min_vd = max(
        float(routed_ir.rules.get("min_via_diameter") or 0.0),
        float(eff.get("min_via_diameter_mm") or 0.0),
    )
    min_vdr = max(
        float(routed_ir.rules.get("min_through_drill") or 0.0),
        float(eff.get("min_via_drill_mm") or 0.0),
    )
    min_ann = max(
        float(routed_ir.rules.get("min_via_annular_width") or 0.0),
        float(eff.get("min_via_annular_width_mm") or 0.0),
    )
    outline = board_polygon(routed_ir)

    res_mm = 0.05
    router, ox, oy, nx, ny, net_to_id = _build_tiled_router(
        routed_ir, ordered_layers, layer_to_idx, res_mm=res_mm, edge_clr=edge_clr,
    )
    info["attempted"] = True

    def _to_cell(x: float, y: float) -> tuple[int, int]:
        ix = max(0, min(nx - 1, round((x - ox) / res_mm)))
        iy = max(0, min(ny - 1, round((y - oy) / res_mm)))
        return ix, iy

    # Group unconnected pairs by net and route shortest pairs first.
    pairs_sorted = sorted(entries, key=lambda row: (math.dist(row[1], row[2]), row[0]))
    by_net_tracks: dict[str, list[MTrack]] = defaultdict(list)
    by_net_vias: dict[str, list[MVia]] = defaultdict(list)

    for net, pt_a, pt_b, hint_li_a, hint_li_b in pairs_sorted:
        nid = net_to_id.get(net)
        if nid is None:
            continue
        nc = routed_ir.netclass_of(net)
        nom_w = float(nc.track_width) if nc else 0.20
        clr = max(board_min_clr, float(nc.clearance) if nc else 0.15) + 0.012
        min_legal_w = board_min_w if board_min_w > 0.0 else 0.127
        min_w = round(min(nom_w, max(min_legal_w, 0.15 if (is_power_net(net) or is_ground_net(net)) else min_legal_w)), 3)
        vd = max(float(nc.via_diameter) if nc else 0.50, min_vd)
        vdr = max(float(nc.via_drill) if nc else 0.25, min_vdr)
        if 0.5 * (vd - vdr) + 1e-6 < min_ann:
            vd = round(vdr + 2.0 * min_ann, 4)
        hclr = max(hole_clr, hole_to_hole, clr) + 0.015

        lmask = _allowed_mask_for_net(
            routed_ir, net, ordered_layers, layer_to_idx, all_plane_layers, pours, intent,
            restrict_hv_power_outer=restrict_hv_power_outer,
        )
        islands = _net_islands(
            routed_ir, net, ordered_layers, layer_to_idx, pours.get(net, set()),
            outer_pour_polys=outer_pour_polys if is_two_layer else None,
        )

        def _pick_island(
            pt: tuple[float, float],
            hint_li: int | None,
            cur_islands: list[list[tuple[float, float, int]]] = islands,
            cur_net: str = net,
        ) -> list[tuple[float, float, int]]:
            best_isl: list[tuple[float, float, int]] | None = None
            best_d = 0.75
            for isl in cur_islands:
                d = min(math.hypot(x - pt[0], y - pt[1]) for x, y, _li in isl)
                if d < best_d:
                    best_d = d
                    best_isl = isl
            if best_isl is not None:
                return best_isl
            if hint_li is not None:
                return [(pt[0], pt[1], hint_li)]
            if is_two_layer:
                qpt = Point(pt[0], pt[1])
                for pli in (1, 0):
                    if any(p.distance(qpt) <= 0.35 for p in outer_pour_polys.get((cur_net, pli), ())):
                        return [(pt[0], pt[1], pli)]
            return [(pt[0], pt[1], 0)]

        isl_a = _pick_island(pt_a, hint_li_a)
        isl_b = _pick_island(pt_b, hint_li_b)
        if isl_a is isl_b:
            isl_a = [(pt_a[0], pt_a[1], hint_li_a if hint_li_a is not None else isl_a[0][2])]
            isl_b = [(pt_b[0], pt_b[1], hint_li_b if hint_li_b is not None else isl_b[0][2])]

        # Take up to 12 closest points per island on allowed layers.
        cand_a = sorted(
            [nd for nd in isl_a if (lmask & (1 << nd[2]))] or isl_a,
            key=lambda nd: math.hypot(nd[0] - pt_b[0], nd[1] - pt_b[1]),
        )[:12]
        cand_b = sorted(
            [nd for nd in isl_b if (lmask & (1 << nd[2]))] or isl_b,
            key=lambda nd: math.hypot(nd[0] - pt_a[0], nd[1] - pt_a[1]),
        )[:12]

        start_map: dict[tuple[int, int, int], tuple[float, float]] = {}
        goal_map: dict[tuple[int, int, int], tuple[float, float]] = {}
        for x, y, li in cand_a:
            ix, iy = _to_cell(x, y)
            start_map.setdefault((ix, iy, li), (x, y))
        for x, y, li in cand_b:
            ix, iy = _to_cell(x, y)
            goal_map.setdefault((ix, iy, li), (x, y))

        # For inner-plane nets (GND/power), seed nearby virtual landing goals directly on the
        # inner plane layer around the smaller/outer island so the router drops a short plane-tap
        # via instead of routing a long outer-layer trace across the board.
        inner_plane_idxs = [
            layer_to_idx[ly] for ly in (pours.get(net, set()) - outer_set)
            if ly in layer_to_idx and (lmask & (1 << layer_to_idx[ly]))
        ]
        target_2l_pours: dict[int, list[Polygon]] = {}
        if inner_plane_idxs:
            a_on_plane = any(nd[2] in inner_plane_idxs for nd in isl_a)
            b_on_plane = any(nd[2] in inner_plane_idxs for nd in isl_b)
            if a_on_plane != b_on_plane:
                pad_pt = pt_a if not a_on_plane else pt_b
                target_map = goal_map if not a_on_plane else start_map
                for pli in inner_plane_idxs:
                    ppoly = plane_polys.get((net, pli))
                    if ppoly is None:
                        continue
                    for rad in (0.6, 1.0, 1.5, 2.2):
                        for ang_deg in range(0, 360, 45):
                            rad_ang = math.radians(ang_deg)
                            gx = round(pad_pt[0] + rad * math.cos(rad_ang), 4)
                            gy = round(pad_pt[1] + rad * math.sin(rad_ang), 4)
                            if ppoly.covers(Point(gx, gy)):
                                ix, iy = _to_cell(gx, gy)
                                target_map.setdefault((ix, iy, pli), (gx, gy))
        elif is_two_layer and outer_pour_polys:
            target_2l_pours = _seed_two_layer_pour_goals(
                net, pt_a, pt_b, isl_a, isl_b, outer_pour_polys, lmask, vd, clr,
                _to_cell, start_map, goal_map,
            )

        starts = list(start_map.keys())
        goals = list(goal_map.keys())
        if not starts or not goals:
            continue

        res = router.route(
            starts,
            goals,
            net_id=nid,
            nominal_width_mm=float(nom_w),
            min_track_width_mm=float(min_w),
            clearance_mm=float(clr),
            via_diameter_mm=float(vd),
            via_drill_mm=float(vdr),
            hole_clearance_mm=float(hclr),
            allow_via=(len(ordered_layers) >= 2),
            allowed_layer_mask=int(lmask),
            free_exit_mm=0.35,
            neckdown_dist_mm=1.6,
            allow_pinch_neckdown=True,
            max_expansions=450_000,
        )
        if res is None:
            continue
        path = res["path"]
        s_key = (path[0][0], path[0][1], path[0][2])
        g_key = (path[-1][0], path[-1][1], path[-1][2])
        exact_s = start_map.get(s_key, pt_a)
        exact_g = goal_map.get(g_key, pt_b)

        converted = _path_to_copper(
            path, net, ordered_layers, ox, oy, res_mm, exact_s, exact_g,
            vd, vdr, min_w, outline, edge_clr,
        )
        if converted is None:
            continue
        new_t, new_v = converted
        # Strip redundant tracks on this net's own solid inner plane layers when a via already connects it.
        if inner_plane_idxs and new_v:
            own_plane_names = {ordered_layers[pli] for pli in inner_plane_idxs}
            new_t = [tr for tr in new_t if tr.layer not in own_plane_names]
        elif target_2l_pours and new_v:
            new_t = _strip_redundant_pour_tracks(new_t, new_v, ordered_layers, target_2l_pours, vd)
        by_net_tracks[net].extend(new_t)
        by_net_vias[net].extend(new_v)

        # Immediately update Rust obstacle field so later stragglers clear this net cleanly.
        for tr in new_t:
            li = layer_to_idx[tr.layer]
            router.add_segment(
                float(tr.points[0][0]), float(tr.points[0][1]),
                float(tr.points[1][0]), float(tr.points[1][1]),
                float(0.5 * tr.width), 1 << li, nid,
            )
        all_mask = (1 << len(ordered_layers)) - 1
        for vi in new_v:
            router.add_circle(float(vi.x), float(vi.y), float(0.5 * vi.diameter), all_mask, nid)
            if vi.drill > 0.0:
                router.add_drill_hole(float(vi.x), float(vi.y), float(0.5 * vi.drill), nid)

    routed_nets = sorted(set(by_net_tracks) | set(by_net_vias))
    if not routed_nets:
        return info

    cl_dir = work_dir / "rust_closer"
    cl_dir.mkdir(parents=True, exist_ok=True)
    cand_board = cl_dir / board_path.name

    def _try_write_and_drc(active_nets: list[str], tag: str) -> tuple[dict, Any, list, list, list]:
        tracks_all = [t for n in active_nets for t in by_net_tracks.get(n, ())]
        vias_all = [v for n in active_nets for v in by_net_vias.get(n, ())]
        apply_instance(
            board_path,
            Instance({}, tracks_all, vias_all, [], [], False),
            cand_board,
            keep_only=None,
            strip="none",
            lock=False,
        )
        for suffix in _PROJECT_SIDECARS:
            side = board_path.with_suffix(suffix)
            if side.is_file() and not cand_board.with_suffix(suffix).is_file():
                shutil.copyfile(side, cand_board.with_suffix(suffix))
        cl_drc = drc.run(cand_board, cl_dir / f"drc_{tag}.json")
        cl_attr = drc.attribute(cl_drc, reference_drc, exclusions=ref_exclusions)
        cl_saved = read_board(cand_board)
        cl_zones = quality.zone_changes(
            source_ir, cl_saved, allowed_new_rule_areas=allowed_new_rule_areas,
        )
        cl_lrules = net_layer_rule_violations(cl_saved, intent)
        cl_poses = {fp.uuid: fp for fp in cl_saved.footprints}
        cl_pose_errs = [
            fp.ref for fp in source_ir.footprints
            if fp.uuid not in cl_poses or not same_pose(fp, cl_poses[fp.uuid])
        ]
        return cl_drc, cl_attr, cl_zones, cl_lrules, cl_pose_errs

    active = list(routed_nets)
    cl_drc, cl_attr, cl_zones, cl_lrules, cl_pose_errs = _try_write_and_drc(active, "pass1")

    def _find_offending_nets(viols: list[dict], cur_active: list[str]) -> set[str]:
        active_set = set(cur_active)
        found: set[str] = set()
        for viol in viols:
            matched_direct = False
            for it in viol.get("items", ()):
                m = _NET_IN_DESC.search(str(it.get("description") or ""))
                if m and m.group(1).strip() in active_set:
                    found.add(m.group(1).strip())
                    matched_direct = True
            if matched_direct:
                continue
            # Proximity fallback (e.g. a newly added signal via starving a nearby GND pad's thermal spokes).
            for it in viol.get("items", ()):
                pos = it.get("pos") or {}
                if "x" not in pos or "y" not in pos:
                    continue
                vx, vy = float(pos["x"]), float(pos["y"])
                best_net: str | None = None
                best_d = 2.5
                for n in cur_active:
                    for vi in by_net_vias.get(n, ()):
                        d = math.hypot(vi.x - vx, vi.y - vy)
                        if d < best_d:
                            best_d = d
                            best_net = n
                    for tr in by_net_tracks.get(n, ()):
                        for px, py in tr.points:
                            d = math.hypot(px - vx, py - vy)
                            if d < best_d:
                                best_d = d
                                best_net = n
                if best_net is not None:
                    found.add(best_net)
        return found

    # Per-net surgical drop (up to 3 passes): if a subset of added nets trips router DRC or
    # new_non_routing (e.g. starved_thermal), drop ONLY those nets and keep all clean closures.
    dropped_all: list[str] = []
    cur_non_routing = int(cur_attr.counts()["new_non_routing"])
    for retry_idx in range(2, 5):
        has_router_err = int(cl_attr.counts()["router_caused"]) > 0
        has_non_routing_err = int(cl_attr.counts()["new_non_routing"]) > cur_non_routing
        if not (has_router_err or has_non_routing_err) or len(active) <= 1:
            break
        offending: list[dict] = []
        if has_router_err:
            offending.extend(cl_attr.router)
        if has_non_routing_err:
            offending.extend(cl_attr.new_other)
        bad_nets = _find_offending_nets(offending, active)
        if not bad_nets or len(bad_nets) >= len(active):
            break
        dropped_all.extend(sorted(bad_nets))
        active = [n for n in active if n not in bad_nets]
        cl_drc, cl_attr, cl_zones, cl_lrules, cl_pose_errs = _try_write_and_drc(active, f"pass{retry_idx}")
    if dropped_all:
        info["dropped_nets"] = sorted(set(dropped_all))

    cl_unrouted = len(cl_drc.get("unconnected_items", ()))
    cur_dangling = sum(
        1 for v in cur_drc.get("violations", ()) if v.get("type") in ("track_dangling", "via_dangling")
    )
    cl_dangling = sum(
        1 for v in cl_drc.get("violations", ()) if v.get("type") in ("track_dangling", "via_dangling")
    )
    info.update(
        unrouted_candidate=cl_unrouted,
        router_drc_candidate=int(cl_attr.counts()["router_caused"]),
        routed_nets=active,
    )

    if (
        cl_attr.counts()["router_caused"] == 0
        and cl_attr.counts()["new_non_routing"] <= cur_attr.counts()["new_non_routing"]
        and not cl_zones
        and not cl_pose_errs
        and not cl_lrules
        and cl_dangling <= cur_dangling
        and cl_unrouted < cur_unrouted
    ):
        return_path_ok = True
        if is_two_layer:
            gaps_before = _two_layer_return_gap_count(routed_ir, intent)
            gaps_after = _two_layer_return_gap_count(read_board(cand_board, include_fill=True), intent)
            info["two_layer_return_gaps_before"] = gaps_before
            info["two_layer_return_gaps_after"] = gaps_after
            return_path_ok = gaps_after <= gaps_before
        if return_path_ok:
            tracks_final = [t for n in active for t in by_net_tracks.get(n, ())]
            vias_final = [v for n in active for v in by_net_vias.get(n, ())]
            info.update(
                accepted=True,
                unrouted_after=cl_unrouted,
                tracks_added=len(tracks_final),
                vias_added=len(vias_final),
                board_path=cand_board,
                drc=cl_drc,
                attribution=cl_attr,
            )
    return info
