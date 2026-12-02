# SPDX-License-Identifier: MIT
"""S6b: Opt-in reference plane synthesis strictly gated behind ``stackup_policy="propose"``.

By default (``stackup_policy="locked"``), the engine NEVER synthesizes or mutates copper
planes on user boards. Only when the caller explicitly passes ``stackup_policy="propose"``
does S6b propose solid board-outline-inset reference plane zones (e.g. ``In1.Cu = GND`` on
4L boards or dual ``In1.Cu`` / ``In4.Cu`` GND planes on 6L boards) for designs lacking
reference planes.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from shapely.geometry import MultiPoint, Point, Polygon
from shapely.ops import voronoi_diagram

from ..eval.legality import board_polygon
from ..ir import Board, is_ground_net, is_power_net, plane_zone_layers
from ..macro import Instance, MZone
from ..macro_proof import apply_instance

STACKUP_POLICIES = ("locked", "propose")


def _is_net_tie(fp) -> bool:
    lib = (fp.lib_id or "").lower()
    if "nettie" in lib or "net_tie" in lib or fp.prefix == "NT":
        return True
    nets = {p.net for p in fp.pads if p.net}
    return len(fp.pads) == 2 and len(nets) == 2 and all(is_ground_net(n) for n in nets)


def detect_net_ties(board: Board) -> list[dict[str, Any]]:
    """Generic detection of star-ground / domain-bridge NetTie footprints on any board."""
    out = []
    for fp in sorted(board.footprints, key=lambda f: f.ref):
        if _is_net_tie(fp):
            nets = sorted({p.net for p in fp.pads if p.net})
            out.append({"ref": fp.ref, "x": fp.x, "y": fp.y, "nets": nets})
    return out


def mounting_hole_keepout_zones(board: Board, *, min_drill_mm: float = 2.0, margin_mm: float = 1.30) -> list[dict[str, Any]]:
    """Generate all-copper-layer circular keepout specs around mounting holes (drill >= min_drill_mm)."""
    ordered = [cl.name for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    if not ordered:
        return []
    edge_clr = max(margin_mm, float(board.rules.get("copper_edge_clearance") or 0.0))
    zones: list[dict[str, Any]] = []
    for fp in sorted(board.footprints, key=lambda f: f.ref):
        for pad in fp.pads:
            if pad.drill is None:
                continue
            d_mm = max(float(pad.drill[0]), float(pad.drill[1]))
            if d_mm < min_drill_mm or (pad.kind != "np_thru_hole" and fp.prefix not in ("H", "MH")):
                continue
            wx, wy = fp.pad_world(pad)
            # 16-gon radius inflated by 1/cos(pi/16) so the chord apothem strictly exceeds drill/2 + edge_clr
            r_mm = (0.5 * d_mm + edge_clr) / math.cos(math.pi / 16.0)
            ring = [
                (round(wx + r_mm * math.cos(2.0 * math.pi * k / 16), 4),
                 round(wy + r_mm * math.sin(2.0 * math.pi * k / 16), 4))
                for k in range(16)
            ]
            # A netted (plated) mounting hole may be meant to bond to its net, so only the
            # pour is kept clear; an unnetted hole also keeps tracks and vias out.
            unnetted = not pad.net
            zones.append({
                "name": f"eai_s6b_hole_{fp.ref}_{pad.number}",
                "layers": ordered,
                "outline": [ring],
                "rule_area": True,
                "keepout": {"zones": True, "tracks": unnetted, "vias": unnetted},
                "radius_mm": round(r_mm, 3),
            })
    return zones


def _domain_pad_centroids(board: Board, net_names: list[str]) -> dict[str, tuple[float, float]]:
    """Compute pad centroids per net, excluding NetTie bridge parts so domains split cleanly."""
    pts_by_net: dict[str, list[tuple[float, float]]] = {n: [] for n in net_names}
    for fp in board.footprints:
        if _is_net_tie(fp):
            continue
        for pad in fp.pads:
            if pad.net in pts_by_net:
                pts_by_net[pad.net].append(fp.pad_world(pad))
    centroids: dict[str, tuple[float, float]] = {}
    for n, pts in pts_by_net.items():
        if pts:
            centroids[n] = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    return centroids


def _partition_polygon_by_domains(
    inset: Polygon,
    centroids: dict[str, tuple[float, float]],
    *,
    moat_mm: float = 0.50,
) -> dict[str, list[list[tuple[float, float]]]]:
    """Partition ``inset`` across >=2 domain centroids via Voronoi clipped to ``inset`` with ``moat_mm`` gap."""
    items = sorted(centroids.items())
    if len(items) < 2:
        return {}
    # Deduplicate coincident centroids with tiny deterministic jitter so Voronoi succeeds
    pts: list[tuple[str, Point]] = []
    seen: set[tuple[int, int]] = set()
    for idx, (net, (cx, cy)) in enumerate(items):
        key = (round(cx * 100), round(cy * 100))
        if key in seen:
            cx += 0.05 * (idx + 1)
        seen.add(key)
        pts.append((net, Point(cx, cy)))

    env = inset.buffer(max(inset.bounds[2] - inset.bounds[0], inset.bounds[3] - inset.bounds[1]))
    diagram = voronoi_diagram(MultiPoint([p for _, p in pts]), envelope=env)
    half_moat = max(0.15, 0.5 * moat_mm)
    result: dict[str, list[list[tuple[float, float]]]] = {}
    for cell in diagram.geoms:
        owner = min(pts, key=lambda item: cell.distance(item[1]))[0]
        clipped = cell.intersection(inset).buffer(-half_moat)
        if clipped.is_empty:
            continue
        polys = [clipped] if clipped.geom_type == "Polygon" else [
            g for g in getattr(clipped, "geoms", ()) if g.geom_type == "Polygon"
        ]
        rings = [
            [(round(float(x), 4), round(float(y), 4)) for x, y in list(p.exterior.coords)[:-1]]
            for p in polys
            if not p.is_empty and p.area > 2.0
        ]
        rings = [r for r in rings if len(r) >= 3]
        if rings:
            result.setdefault(owner, []).extend(rings)
    return result


def _ground_domain_nets(board: Board) -> list[str]:
    gnds = [n for n in board.nets if is_ground_net(n.name) and n.pads >= 2]
    if not gnds:
        gnds = [n for n in board.nets if is_ground_net(n.name)]
    gnds.sort(key=lambda n: (-n.pads, n.name))
    return [n.name for n in gnds[:4]]


def _power_domain_nets(board: Board) -> list[str]:
    pwrs = [n for n in board.nets if is_power_net(n.name) and not is_ground_net(n.name) and n.pads >= 2]
    if not pwrs:
        pwrs = [n for n in board.nets if is_power_net(n.name) and not is_ground_net(n.name)]
    pwrs.sort(key=lambda n: (-n.pads, n.name))
    return [n.name for n in pwrs[:3]]


def propose_planes(
    board: Board,
    intent: dict | None = None,
    *,
    stackup_policy: str = "locked",
) -> dict[str, Any]:
    """Propose solid reference plane zones ONLY when ``stackup_policy == "propose"``."""
    if stackup_policy not in STACKUP_POLICIES:
        raise ValueError(f"unsupported stackup_policy {stackup_policy!r}; valid: {STACKUP_POLICIES}")
    if stackup_policy != "propose":
        return {"applied": False, "reason": "stackup_policy_locked", "zones": []}

    ordered = [cl for cl in sorted(board.copper_layers, key=lambda c: c.index)]
    n_layers = len(ordered)
    if n_layers < 2:
        return {"applied": False, "reason": "single_layer_board", "zones": []}

    outline = board_polygon(board)
    if outline is None or outline.is_empty:
        return {"applied": False, "reason": "missing_outline", "zones": []}
    edge = max(float(board.rules.get("copper_edge_clearance") or 0.0), 0.30)
    inset = outline.buffer(-edge)
    if inset.is_empty:
        return {"applied": False, "reason": "outline_too_small", "zones": []}

    polys = [inset] if inset.geom_type == "Polygon" else [g for g in getattr(inset, "geoms", ()) if g.geom_type == "Polygon"]
    rings = [
        [(round(float(x), 4), round(float(y), 4)) for x, y in list(p.exterior.coords)[:-1]]
        for p in polys
        if not p.is_empty and p.area > 1.0
    ]
    rings = [r for r in rings if len(r) >= 3]
    if not rings:
        return {"applied": False, "reason": "no_valid_inset_polygon", "zones": []}

    by_canon = {cl.name: cl.canonical for cl in ordered}
    name_by_canon = {cl.canonical: cl.name for cl in ordered}
    existing = plane_zone_layers(board)
    covered_layers = {by_canon.get(n, n) for lyrs in existing.values() for n in lyrs}
    gnd_nets = _ground_domain_nets(board)
    pwr_nets = _power_domain_nets(board)
    gnd_net = gnd_nets[0] if gnd_nets else None
    pwr_net = pwr_nets[0] if pwr_nets else None
    if gnd_net is None:
        return {"applied": False, "reason": "no_ground_net", "zones": []}

    moat_mm = max(0.50, 2.0 * float(board.rules.get("min_clearance") or 0.2))
    net_ties = detect_net_ties(board)
    hole_keepouts = mounting_hole_keepout_zones(board)

    def _emit_domain_layer(layer_name: str, nets: list[str], prefix: str, priority: int) -> list[dict[str, Any]]:
        if len(nets) >= 2 and isinstance(inset, Polygon):
            centroids = _domain_pad_centroids(board, nets)
            if len(centroids) >= 2:
                parts = _partition_polygon_by_domains(inset, centroids, moat_mm=moat_mm)
                if len(parts) >= 2:
                    return [
                        {
                            "name": f"{prefix}_{idx}",
                            "net": net,
                            "layers": [layer_name],
                            "outline": part_rings,
                            "pad_connection": "thermal",
                            "priority": priority,
                        }
                        for idx, (net, part_rings) in enumerate(sorted(parts.items()), start=1)
                    ]
        return [{
            "name": prefix,
            "net": nets[0],
            "layers": [layer_name],
            "outline": rings,
            "pad_connection": "thermal",
            "priority": priority,
        }]

    proposed: list[dict[str, Any]] = []
    if n_layers == 2:
        if "B.Cu" not in covered_layers:
            proposed.append({
                "name": "eai_s6b_gnd_bot",
                "net": gnd_net,
                "layers": [name_by_canon["B.Cu"]],
                "outline": rings,
                "pad_connection": "thermal",
                "priority": 0,
            })
    elif n_layers == 4:
        in1 = ordered[1].canonical
        in2 = ordered[2].canonical
        if in1 not in covered_layers:
            proposed.extend(_emit_domain_layer(name_by_canon[in1], gnd_nets, "eai_s6b_gnd_l2", 1))
        if in2 not in covered_layers and pwr_nets:
            proposed.extend(_emit_domain_layer(name_by_canon[in2], pwr_nets, "eai_s6b_pwr_l3", 1))
    else:
        # 6L+ Hartley dual-GND shielding: L2 and L(N-1) solid GND planes.
        gnd_targets = (ordered[1].canonical, ordered[-2].canonical)
        for idx, canon in enumerate(gnd_targets, start=1):
            if canon not in covered_layers:
                proposed.extend(_emit_domain_layer(name_by_canon[canon], gnd_nets, f"eai_s6b_gnd_{idx}", 1))

    if not proposed:
        return {"applied": False, "reason": "planes_already_present", "zones": []}
    return {
        "applied": True,
        "reason": "proposed",
        "zones": proposed,
        "net_ties": net_ties,
        "mounting_hole_keepouts": hole_keepouts,
    }


class S6bError(RuntimeError):
    """The proposed S6b planes could not be written or did not read back from the saved board."""


def apply_proposed_planes(
    board_path: str | Path,
    out_board: str | Path,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Write proposed S6b planes and hole keepouts onto a board copy and prove them by read-back.

    P8-safe: ``board_path`` is never modified. Planes are written unlocked so they refill cleanly.
    Raises :class:`S6bError` when a proposed zone or keepout is missing from the saved board.
    """
    from ..io.kicad import read_board

    zones_spec = proposal.get("zones") or []
    if not proposal.get("applied") or not zones_spec:
        return {"applied": False, "zones_added": 0, "keepouts_added": 0, "board": None}
    src = Path(board_path).resolve()
    dst = Path(out_board).resolve()
    if src == dst:
        raise S6bError("S6b must write to a copy, never the input board")
    mzones = [
        MZone(
            layers=list(z["layers"]),
            net=str(z["net"]),
            outline=[list(ring) for ring in z["outline"]],
            pad_connection=str(z.get("pad_connection", "thermal")),
            name=str(z.get("name", "")),
            priority=int(z.get("priority", 0)),
        )
        for z in zones_spec
    ]
    keepouts = [
        {"name": k["name"], "layers": list(k["layers"]), "outline": [list(r) for r in k["outline"]],
         "keepout": dict(k.get("keepout") or {"zones": True, "tracks": False, "vias": False})}
        for k in proposal.get("mounting_hole_keepouts") or ()
    ]
    apply_instance(src, Instance({}, [], [], mzones, [], False), dst, keep_only=None, strip="none",
                   lock=False, rule_areas=keepouts)

    saved = read_board(dst)
    saved_zones = {z.get("name"): z for z in saved.zones}
    saved_areas = {r.get("name"): r for r in saved.rule_areas}
    missing = [z.name for z in mzones
               if z.name not in saved_zones or saved_zones[z.name].get("net") != z.net
               or sorted(saved_zones[z.name].get("layers", ())) != sorted(z.layers)]
    missing += [k["name"] for k in keepouts if k["name"] not in saved_areas]
    if missing:
        raise S6bError(f"S6b zones missing from the saved board after write: {', '.join(sorted(missing))}")
    return {
        "applied": True,
        "zones_added": len(mzones),
        "keepouts_added": len(keepouts),
        "board": str(dst),
        "zone_uuids": sorted(saved_zones[z.name]["uuid"] for z in mzones),
        "keepout_uuids": sorted(saved_areas[k["name"]]["uuid"] for k in keepouts),
        "zones": [{"name": z.name, "net": z.net, "layers": list(z.layers)} for z in mzones],
    }


def stage_planes(board_path: str | Path, out_dir: str | Path, intent: dict | None) -> tuple[Path, dict[str, Any]]:
    """Run S6b ``propose`` on a board file and return ``(board to route next, stage report)``.

    The returned board is the S6b copy when planes were written, else ``board_path`` unchanged.
    ``report["authorized_zones"]`` holds the definitions of the zones S6b added, for reviews that
    must accept exactly those additions (``quality.zone_changes(authorized_new_zones=...)``).
    """
    from .. import quality
    from ..io.kicad import read_board

    src = Path(board_path).resolve()
    proposal = propose_planes(read_board(src), intent, stackup_policy="propose")
    state: dict[str, Any] = {"proposed": bool(proposal.get("applied")), "reason": proposal.get("reason")}
    if not proposal.get("applied"):
        return src, state
    out = Path(out_dir).resolve() / src.name
    applied = apply_proposed_planes(src, out, proposal)
    state.update({k: v for k, v in applied.items() if k != "board"}, s6b_board=applied.get("board"))
    if not applied.get("applied"):
        return src, state
    state["authorized_zones"] = quality.zone_definitions(read_board(out),
                                                         applied["zone_uuids"] + applied["keepout_uuids"])
    return out, state
