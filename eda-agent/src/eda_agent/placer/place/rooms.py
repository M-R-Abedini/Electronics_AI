# SPDX-License-Identifier: MIT
"""Deterministic hierarchical floorplan room partitioner & adaptive IC escape aprons (Wave 2).

Zero raw coordinates in intent (Law P1): room polygons are derived deterministically from
board outline, fixed edge connectors, schematic sheets or netlist domain topology, and
courtyard area budgets, then compiled into native Rust ``DomainTerm`` constraints.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from shapely.geometry import Point, Polygon
from shapely.geometry import box as shapely_box
from shapely.ops import unary_union

from ..eval import legality
from ..eval.emc_safety import classify_instrumentation_thermal_parts
from ..intent import model
from ..ir import Board, Footprint, is_ground_net, is_power_net

MIN_MOVABLE_FOR_ROOMS = 25
MAX_AUTO_ROOMS = 5
MIN_ROOM_PARTS = 5
MIN_ROOM_AREA_FRAC = 0.06
GLOBAL_RAIL_DEGREE = 8

_DOMAIN_TARGET_DENSITY = {
    "hv_mains": 0.42,
    "rf": 0.45,
    "power_switching": 0.52,
    "analog": 0.48,
    "digital": 0.46,
    "io": 0.52,
    "mixed": 0.50,
}

_RIGID_DOMAINS = frozenset({"hv_mains", "rf"})

_INCOMPATIBLE_DOMAIN_ISOLATION_MM: dict[frozenset[str], float] = {
    frozenset({"hv_mains", "digital"}): 3.0,
    frozenset({"hv_mains", "analog"}): 3.5,
    frozenset({"hv_mains", "rf"}): 3.5,
    frozenset({"hv_mains", "io"}): 3.0,
    frozenset({"hv_mains", "power_switching"}): 2.5,
    frozenset({"hv_mains", "mixed"}): 3.0,
    frozenset({"power_switching", "rf"}): 2.0,
    frozenset({"power_switching", "analog"}): 1.6,
    frozenset({"digital", "rf"}): 1.4,
    frozenset({"digital", "analog"}): 1.0,
}

_NON_IC_PREFIXES = frozenset({"J", "P", "H", "MH", "TP", "CN", "CON", "FID", "HOLE", "MTG"})


@dataclass
class RoomSpec:
    name: str
    domain: str
    members: list[str]
    fixed_anchors: list[str] = field(default_factory=list)
    sheet: str | None = None
    edge_affinity: str | None = None
    boundary_mode: str = "elastic"
    isolation_mm: float = 0.0
    max_density: float = 0.50
    board_region_ref: str | None = None
    confirmed: bool = False


@dataclass
class RoomGeom:
    spec: RoomSpec
    polygon: Polygon
    rings: list[list[tuple[float, float]]]
    effective_mode: str
    area_mm2: float
    member_area_mm2: float
    density: float
    target_xy: tuple[float, float]


@dataclass
class RoomPlan:
    rooms: list[RoomGeom]
    member_to_room: dict[str, str]
    bridge_refs: dict[str, tuple[str, str]]
    bridge_polys: dict[str, Polygon]
    inter_isolation: dict[tuple[str, str], float]
    ic_aprons: dict[str, float]
    source: str
    warnings: list[str] = field(default_factory=list)

    def to_summary(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "room_count": len(self.rooms),
            "bridge_count": len(self.bridge_refs),
            "ic_apron_count": len(self.ic_aprons),
            "ic_aprons_mm": {k: round(v, 3) for k, v in sorted(self.ic_aprons.items())},
            "warnings": list(self.warnings),
            "rooms": [
                {
                    "name": rg.spec.name,
                    "domain": rg.spec.domain,
                    "members": len(rg.spec.members),
                    "fixed_anchors": list(rg.spec.fixed_anchors),
                    "requested_mode": rg.spec.boundary_mode,
                    "effective_mode": rg.effective_mode,
                    "area_mm2": round(rg.area_mm2, 1),
                    "member_area_mm2": round(rg.member_area_mm2, 1),
                    "density": round(rg.density, 3),
                    "rings": rg.rings,
                }
                for rg in self.rooms
            ],
            "bridges": {k: list(v) for k, v in sorted(self.bridge_refs.items())},
        }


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


def _poly_rings(poly: Polygon) -> list[list[tuple[float, float]]]:
    rings: list[list[tuple[float, float]]] = []
    for p in _iter_polys(poly):
        coords = [(round(float(x), 4), round(float(y), 4)) for x, y in list(p.exterior.coords)[:-1]]
        if len(coords) >= 3:
            rings.append(coords)
    return rings


def _is_major_ic(fp: Footprint) -> bool:
    return len(fp.pads) >= 8 and fp.prefix.upper() not in _NON_IC_PREFIXES


def _min_pad_pitch_mm(fp: Footprint) -> float:
    """Estimate minimum adjacent perimeter pad center-to-center pitch (mm)."""
    pts = [p.local for p in fp.pads]
    n = len(pts)
    if n < 4:
        return 99.0
    # Exclude central exposed thermal pad (usually nearest centroid with huge area)
    cx = sum(p[0] for p in pts) / n
    cy = sum(p[1] for p in pts) / n
    perim = [p for p in pts if math.hypot(p[0] - cx, p[1] - cy) > 0.35]
    if len(perim) < 4:
        perim = pts
    best = 99.0
    for i in range(len(perim)):
        ax, ay = perim[i]
        for j in range(i + 1, len(perim)):
            d = math.hypot(ax - perim[j][0], ay - perim[j][1])
            if 0.12 < d < best:
                best = d
    return best


def compute_ic_escape_aprons(
    board: Board,
    fixed: set[str],
    intent: dict | None = None,
    *,
    reserved_refs: set[str] | None = None,
) -> dict[str, float]:
    """Compute density-budgeted fine-pitch IC escape aprons (mm) so passives do not choke QFN/QFP exits.

    Matches human senior-engineer courtyard breathing room (0.30-0.65 mm on fine-pitch >= 16-pin ICs)
    while scaling down smoothly on high-utilization boards to protect S4 legality.
    """
    bpoly = legality.board_polygon(board)
    if bpoly is None or bpoly.is_empty:
        return {}
    usable_area = max(float(bpoly.area), 1.0)
    side_cy: dict[str, float] = {"F": 0.0, "B": 0.0}
    for fp in board.footprints:
        sk = fp.side if fp.side in side_cy else "F"
        side_cy[sk] += max(0.0, float(fp.courtyard_area))

    skip_refs = set(reserved_refs or ())
    raw_aprons: dict[str, tuple[float, str, float]] = {}  # ref -> (halo_mm, side, perimeter_mm)
    for fp in board.footprints:
        if fp.ref in fixed or fp.locked or fp.ref in skip_refs:
            continue
        if len(fp.pads) < 16 or fp.prefix.upper() in _NON_IC_PREFIXES:
            continue
        pitch = _min_pad_pitch_mm(fp)
        if pitch > 0.85:
            continue
        sk = fp.side if fp.side in side_cy else "F"
        util = side_cy[sk] / usable_area
        if util >= 0.72:
            continue
        high_pin = len(fp.pads) >= 36
        if util < 0.35:
            halo = 0.42 if high_pin else 0.36
        elif util < 0.55:
            halo = 0.38 if high_pin else 0.32
        else:
            halo = 0.28 if high_pin else 0.22
        # Tighter pitch (0.40-0.50 mm) benefits from slightly more escape breathing room
        if pitch <= 0.52 and util < 0.55:
            halo = min(0.45, halo + 0.04)
        bx = fp.box()
        perim = 2.0 * max(0.5, (bx[2] - bx[0]) + (bx[3] - bx[1]))
        raw_aprons[fp.ref] = (halo, sk, perim)

    if not raw_aprons:
        return {}

    # Budget guard per side: added apron area must leave >= 18% open whitespace on that side
    out: dict[str, float] = {}
    for sk in ("F", "B"):
        side_items = [(r, h, p) for r, (h, s, p) in raw_aprons.items() if s == sk]
        if not side_items:
            continue
        headroom = max(0.0, 0.82 * usable_area - side_cy[sk])
        est_added = sum(h * p + 4.0 * h * h for _r, h, p in side_items)
        scale = min(1.0, headroom / est_added) if est_added > 1e-6 else 0.0
        for r, h, _p in side_items:
            eff = round(h * scale, 3)
            if eff >= 0.18:
                out[r] = eff
    return out


def _build_signal_graph(board: Board) -> tuple[dict[str, dict[str, float]], dict[str, set[str]]]:
    """Weighted footprint-to-footprint signal graph ignoring GND and global power rails."""
    net_refs: dict[str, set[str]] = defaultdict(set)
    for fp in board.footprints:
        for net in fp.nets:
            if not net or net.startswith("unconnected-(") or is_ground_net(net):
                continue
            net_refs[net].add(fp.ref)

    adj: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    sig_nets_by_ref: dict[str, set[str]] = defaultdict(set)
    for net, refs in net_refs.items():
        deg = len(refs)
        if deg < 2:
            continue
        if is_power_net(net) and deg >= GLOBAL_RAIL_DEGREE:
            continue
        if deg >= 14:
            continue
        w = (0.35 if is_power_net(net) else 1.0) * (2.0 if deg == 2 else 1.5 / max(1, deg - 1))
        rlist = sorted(refs, key=model.natural_key)
        for r in rlist:
            if not is_power_net(net):
                sig_nets_by_ref[r].add(net)
        for i in range(len(rlist)):
            a = rlist[i]
            for j in range(i + 1, len(rlist)):
                b = rlist[j]
                adj[a][b] += w
                adj[b][a] += w
    return adj, sig_nets_by_ref


def _classify_domain(
    refs: list[str],
    by_ref: dict[str, Footprint],
    intent: dict | None,
    board: Board,
    analog_refs: set[str],
    hot_power_refs: set[str],
    *,
    sheet_hint: str | None = None,
) -> str:
    parts_meta = (intent or {}).get("parts") or {}
    nets_meta = (intent or {}).get("nets") or {}
    nc_clr = {nc.name: float(nc.clearance or 0.0) for nc in board.netclasses}
    net_to_nc = {n.name: n.netclass for n in board.nets}

    votes: dict[str, float] = defaultdict(float)
    if sheet_hint:
        sh = sheet_hint.lower()
        if any(tok in sh for tok in ("mains", "hv", "ac_in", "line", "primary")):
            votes["hv_mains"] += 8.0
        if any(tok in sh for tok in ("rf", "antenna", "radio", "pll", "vco", "sdr", "hmc", "adf")):
            votes["rf"] += 7.0
        if any(tok in sh for tok in ("power", "dcdc", "dc-dc", "buck", "boost", "mppt", "psu", "limiter")):
            votes["power_switching"] += 6.5
        if any(tok in sh for tok in ("analog", "audio", "dac", "adc", "amp", "ecg", "afe", "sensor")):
            votes["analog"] += 6.5
        if any(tok in sh for tok in ("usb", "conn", "iobuff", "buffer", "lvds", "eth", "poe", "port", "led")):
            votes["io"] += 5.5
        if any(tok in sh for tok in ("mcu", "fpga", "micro", "cpu", "rp2040", "esp32", "digital", "mux", "expand")):
            votes["digital"] += 6.5

    _rf_ic_kw = ("rfsw", "hmc", "adf4", "sx12", "cc11", "cc13", "nrf5", "balun", "0900pc", "0900fm", "2450", "lna", "pa_", "saw")
    _analog_ic_kw = ("es90", "pcm5", "pcm1", "cs43", "ak44", "opa", "ina", "ads1", "sgm82", "tpa", "max98", "lm358", "ad8", "mcp60", "tlv9")
    _digital_ic_kw = ("rp2040", "stm32", "ch32", "esp32", "cy7c", "ice40", "ft232", "ft2232", "w25q", "fxma", "txb", "74lvc", "sn74", "hc595", "atmel", "atmega")

    analog_hits = 0
    for r in refs:
        fp = by_ref.get(r)
        if fp is None:
            continue
        role = ((parts_meta.get(r, {}).get("role") or {}).get("value")) or ""
        desc = f"{fp.value} {fp.lib_id}".lower()
        # Only true switching converters vote power_switching; linear LDOs stay quiet with the domain they feed.
        if role in ("converter_ic", "converter_inductor", "converter_diode", "power_switch"):
            votes["power_switching"] += 3.5
        elif role == "esd":
            votes["io"] += 1.5

        if _is_major_ic(fp):
            if any(tok in desc for tok in _rf_ic_kw):
                votes["rf"] += 5.0
            elif any(tok in desc for tok in _analog_ic_kw):
                votes["analog"] += 5.0
            elif any(tok in desc for tok in _digital_ic_kw):
                votes["digital"] += 4.5
            elif role not in ("converter_ic", "power_switch", "linear_regulator") and len(fp.pads) >= 16:
                votes["digital"] += 2.5

        if r in analog_refs:
            analog_hits += 1
        if r in hot_power_refs:
            votes["power_switching"] += 1.2
        for net in fp.nets:
            if not net:
                continue
            nc = net_to_nc.get(net)
            if nc and nc_clr.get(nc, 0.0) >= 1.2:
                votes["hv_mains"] += 4.0
            ncls = ((nets_meta.get(net, {}).get("class") or {}).get("value")) or ""
            if ncls == "RF":
                votes["rf"] += 3.0
            elif ncls == "SENSITIVE_ANALOG":
                votes["analog"] += 2.5
            elif ncls == "SW_NODE":
                votes["power_switching"] += 3.0
            elif ncls in ("DIFF_PAIR", "HIGH_SPEED", "CLOCK"):
                votes["digital"] += 0.6

    # Cap noisy heuristic analog_refs votes so a few stray sense pins cannot override a large digital sheet/MCU.
    if analog_hits > 0:
        frac = analog_hits / max(1, len(refs))
        if analog_hits >= 3 and frac >= 0.18:
            votes["analog"] += min(4.0, 1.2 * analog_hits)
        else:
            votes["analog"] += min(1.5, 0.5 * analog_hits)

    if not votes:
        return "digital"
    return max(sorted(votes.items()), key=lambda kv: kv[1])[0]


def _pair_isolation_mm(
    dom_a: str,
    dom_b: str,
    name_a: str,
    name_b: str,
    overrides: dict[tuple[str, str], float],
) -> float:
    pk = (name_a, name_b) if model.natural_key(name_a) <= model.natural_key(name_b) else (name_b, name_a)
    if pk in overrides:
        return overrides[pk]
    if dom_a == dom_b:
        return 0.0
    return _INCOMPATIBLE_DOMAIN_ISOLATION_MM.get(frozenset({dom_a, dom_b}), 0.0)


def _domains_compatible_for_merge(dom_a: str, dom_b: str) -> bool:
    if dom_a == dom_b:
        return True
    return _INCOMPATIBLE_DOMAIN_ISOLATION_MM.get(frozenset({dom_a, dom_b}), 0.0) <= 0.0


def infer_rooms(
    board: Board,
    intent: dict | None,
    fixed: set[str],
) -> tuple[list[RoomSpec], dict[str, tuple[str, str]], dict[tuple[str, str], float], str]:
    """Discover functional floorplan rooms from explicit intent, schematic sheets, or netlist topology."""
    by_ref = {fp.ref: fp for fp in board.footprints}
    movable_refs = sorted(
        (fp.ref for fp in board.footprints if fp.ref not in fixed and not fp.locked),
        key=model.natural_key,
    )
    movable_set = set(movable_refs)
    fixed_refs = sorted(fixed, key=model.natural_key)

    inter_iso: dict[tuple[str, str], float] = {}
    for iso_claim in (intent or {}).get("rooms_inter_isolation") or ():
        if model.is_uncertain(iso_claim):
            continue
        iv = iso_claim.get("value") or {}
        ra, rb = str(iv.get("room_a") or ""), str(iv.get("room_b") or "")
        if ra and rb and ra != rb:
            pk = (ra, rb) if model.natural_key(ra) <= model.natural_key(rb) else (rb, ra)
            inter_iso[pk] = max(inter_iso.get(pk, 0.0), float(iv.get("min_mm", 0.0)))

    adj, sig_nets_by_ref = _build_signal_graph(board)
    analog_refs, hot_power_refs = classify_instrumentation_thermal_parts(board, intent)

    # Priority 0: Explicit intent rooms claims
    explicit_claims = [c for c in ((intent or {}).get("rooms") or ()) if not model.is_uncertain(c)]
    if explicit_claims:
        specs: list[RoomSpec] = []
        assigned: set[str] = set()
        for c in explicit_claims:
            rv = c.get("value") or {}
            name = str(rv["name"])
            dom = str(rv.get("domain") or "mixed")
            confirmed = bool(c.get("confirmed_by_user")) or model.is_hard(c)
            mems = [r for r in (rv.get("members") or ()) if r in movable_set and r not in assigned]
            if not mems and rv.get("sheet"):
                sh_q = str(rv["sheet"]).strip("/")
                mems = [
                    r for r in movable_refs
                    if r not in assigned and (by_ref[r].sheet or "").strip("/").startswith(sh_q)
                ]
            assigned.update(mems)
            f_ancs = [r for r in (rv.get("members") or ()) if r in fixed]
            bmode = str(rv.get("boundary_mode") or ("rigid" if (confirmed or dom in _RIGID_DOMAINS) else "elastic"))
            specs.append(RoomSpec(
                name=name,
                domain=dom,
                members=sorted(mems, key=model.natural_key),
                fixed_anchors=sorted(f_ancs, key=model.natural_key),
                sheet=rv.get("sheet"),
                edge_affinity=rv.get("edge_affinity"),
                boundary_mode=bmode,
                isolation_mm=float(rv.get("isolation_mm") or 0.0),
                max_density=float(rv.get("max_density") or _DOMAIN_TARGET_DENSITY.get(dom, 0.50)),
                board_region_ref=rv.get("board_region_ref"),
                confirmed=confirmed,
            ))
        # Assign remaining unassigned movable parts to strongest connected explicit room
        if specs and len(assigned) < len(movable_refs):
            for r in movable_refs:
                if r in assigned:
                    continue
                best_idx = 0
                best_w = -1.0
                for idx, sp in enumerate(specs):
                    w = sum(adj[r].get(m, 0.0) for m in sp.members) + sum(adj[r].get(f, 0.0) for f in sp.fixed_anchors)
                    if w > best_w:
                        best_w = w
                        best_idx = idx
                specs[best_idx].members.append(r)
        specs = [sp for sp in specs if sp.members]
        if len(specs) >= 2 or any(sp.board_region_ref for sp in specs):
            bridges = _detect_bridges(specs, sig_nets_by_ref, by_ref)
            return specs, bridges, inter_iso, "intent"

    # Priority 0b: Named KiCad Rule Areas prefixed with ROOM_
    room_areas = [
        ra for ra in board.rule_areas
        if str(ra.get("name") or "").upper().startswith("ROOM_") and ra.get("polygons")
    ]
    if room_areas:
        specs = []
        area_polys = []
        for ra in sorted(room_areas, key=lambda x: model.natural_key(str(x.get("name") or ""))):
            rname = str(ra["name"])
            polys = [Polygon(ring).buffer(0) for ring in ra.get("polygons") or () if len(ring) >= 3]
            if not polys:
                continue
            u = unary_union(polys)
            if u.is_empty:
                continue
            area_polys.append((rname, u))
        if area_polys:
            bins: dict[str, list[str]] = {rn: [] for rn, _ in area_polys}
            unassigned_r: list[str] = []
            for r in movable_refs:
                fp = by_ref[r]
                pt = Point(fp.x, fp.y)
                hit = next((rn for rn, poly in area_polys if poly.contains(pt)), None)
                if hit is not None:
                    bins[hit].append(r)
                else:
                    unassigned_r.append(r)
            for r in unassigned_r:
                best_rn = max(
                    (rn for rn, _ in area_polys),
                    key=lambda rn: sum(adj[r].get(m, 0.0) for m in bins[rn]),
                )
                bins[best_rn].append(r)
            for rn, _ in area_polys:
                mems = sorted(bins[rn], key=model.natural_key)
                if not mems:
                    continue
                dom = _classify_domain(mems, by_ref, intent, board, analog_refs, hot_power_refs, sheet_hint=rn)
                specs.append(RoomSpec(
                    name=rn,
                    domain=dom,
                    members=mems,
                    boundary_mode="rigid",
                    max_density=_DOMAIN_TARGET_DENSITY.get(dom, 0.50),
                    board_region_ref=rn,
                    confirmed=True,
                ))
            if specs:
                bridges = _detect_bridges(specs, sig_nets_by_ref, by_ref)
                return specs, bridges, inter_iso, "rule_area"

    if len(movable_refs) < MIN_MOVABLE_FOR_ROOMS:
        return [], {}, inter_iso, "too_small"

    total_mov_area = max(1.0, sum(max(0.2, by_ref[r].courtyard_area) for r in movable_refs))

    # Priority 1: Multi-sheet schematic hierarchy (>= 2 populated sheets)
    sheet_groups: dict[str, list[str]] = defaultdict(list)
    untagged: list[str] = []
    for r in movable_refs:
        raw_sh = (by_ref[r].sheet or "").strip("/")
        top_sh = raw_sh.split("/")[0].strip() if raw_sh else ""
        if top_sh and top_sh.lower() not in ("root", "根目录"):
            sheet_groups[top_sh].append(r)
        else:
            untagged.append(r)

    real_sheets = [
        (sh, mems) for sh, mems in sorted(sheet_groups.items(), key=lambda kv: model.natural_key(kv[0]))
        if len(mems) >= MIN_ROOM_PARTS
    ]
    if len(real_sheets) >= 2:
        clusters: list[dict[str, Any]] = []
        for sh, mems in real_sheets:
            dom = _classify_domain(mems, by_ref, intent, board, analog_refs, hot_power_refs, sheet_hint=sh)
            clusters.append({"name": sh, "domain": dom, "members": list(mems), "sheet": sh})
        # Merge any tiny sheets + untagged parts into strongest signal-connected sheet room
        leftovers = list(untagged)
        for sh, mems in sorted(sheet_groups.items()):
            if len(mems) < MIN_ROOM_PARTS:
                leftovers.extend(mems)
        for r in leftovers:
            best_i = max(
                range(len(clusters)),
                key=lambda i: (sum(adj[r].get(m, 0.0) for m in clusters[i]["members"]), -len(clusters[i]["members"])),
            )
            clusters[best_i]["members"].append(r)
        clusters = _merge_clusters(clusters, adj, by_ref, total_mov_area, max_rooms=MAX_AUTO_ROOMS)
        specs = _clusters_to_specs(clusters, fixed_refs, adj, by_ref)
        if len(specs) >= 2:
            bridges = _detect_bridges(specs, sig_nets_by_ref, by_ref)
            return specs, bridges, inter_iso, "sheets"

    # Priority 2: Flat-schematic topological domain + major-IC anchor clustering
    seeds: list[dict[str, Any]] = []
    seeded_refs: set[str] = set()
    parts_meta = (intent or {}).get("parts") or {}

    # 2a. Explicit switching converter blocks become dedicated power_switching seeds
    for blk in (intent or {}).get("blocks") or ():
        if model.is_uncertain(blk):
            continue
        bv = blk.get("value") or {}
        anc = bv.get("anchor")
        if not anc or anc not in movable_set or anc in seeded_refs:
            continue
        anc_role = ((parts_meta.get(anc, {}).get("role") or {}).get("value")) or ""
        if anc_role in ("converter_ic", "power_switch") or bv.get("kind") in ("buck", "boost", "converter", "power"):
            mems = [r for r in (bv.get("members") or [anc]) if r in movable_set and r not in seeded_refs]
            if anc not in mems:
                mems.insert(0, anc)
            seeded_refs.update(mems)
            seeds.append({"name": f"pwr_{anc}", "domain": "power_switching", "anchor": anc, "members": mems, "sheet": None})

    # 2b. Remaining movable major ICs (>= 8 pads) become functional core seeds
    major_ics = sorted(
        (r for r in movable_refs if r not in seeded_refs and _is_major_ic(by_ref[r])),
        key=lambda r: (-len(by_ref[r].pads), model.natural_key(r)),
    )
    for ic_ref in major_ics:
        seeded_refs.add(ic_ref)
        dom = _classify_domain([ic_ref], by_ref, intent, board, analog_refs, hot_power_refs)
        seeds.append({"name": f"room_{ic_ref}", "domain": dom, "anchor": ic_ref, "members": [ic_ref], "sheet": None})

    if len(seeds) < 2:
        return [], {}, inter_iso, "single_core"

    # 2c. Deterministic 6-iteration harmonic label propagation over signal graph
    n_seeds = len(seeds)
    seed_owner: dict[str, int] = {}
    for si, sd in enumerate(seeds):
        for r in sd["members"]:
            seed_owner[r] = si

    scores: dict[str, list[float]] = {}
    for r in movable_refs:
        vec = [0.0] * n_seeds
        if r in seed_owner:
            vec[seed_owner[r]] = 1.0
        scores[r] = vec
    # Fixed anchors carry gentle tie-break signal from directly connected seeds
    fixed_scores: dict[str, list[float]] = {}
    for fr in fixed_refs:
        vec = [0.0] * n_seeds
        tot = 0.0
        for nb, w in adj[fr].items():
            if nb in seed_owner:
                vec[seed_owner[nb]] += w
                tot += w
        if tot > 0.0:
            vec = [v / tot for v in vec]
        fixed_scores[fr] = vec

    for _it in range(6):
        next_scores: dict[str, list[float]] = {}
        for r in movable_refs:
            if r in seed_owner:
                next_scores[r] = scores[r]
                continue
            acc = [0.0] * n_seeds
            tot_w = 0.0
            for nb, w in adj[r].items():
                if nb in scores:
                    sv = scores[nb]
                    for k in range(n_seeds):
                        acc[k] += w * sv[k]
                    tot_w += w
                elif nb in fixed_scores:
                    sv = fixed_scores[nb]
                    for k in range(n_seeds):
                        acc[k] += 0.5 * w * sv[k]
                    tot_w += 0.5 * w
            if tot_w > 1e-9:
                next_scores[r] = [v / tot_w for v in acc]
            else:
                next_scores[r] = scores[r]
        scores = next_scores

    # Assign each non-seed movable part to its highest-affinity seed (fallback: nearest seed via explicit target or shared power rail)
    for r in movable_refs:
        if r in seed_owner:
            continue
        vec = scores[r]
        best_s = max(range(n_seeds), key=lambda k: (round(vec[k], 6), -k))
        if vec[best_s] <= 1e-9:
            # Check intent target ref first
            tref = (((parts_meta.get(r) or {}).get("target") or {}).get("value") or {}).get("ref")
            if tref in seed_owner:
                best_s = seed_owner[tref]
            else:
                # Shared rail fallback (prefer seed sharing the most nets)
                fp_nets = {n for n in by_ref[r].nets if n and not is_ground_net(n)}
                best_s = max(
                    range(n_seeds),
                    key=lambda k: (len(fp_nets & by_ref[seeds[k]["anchor"]].nets), -len(seeds[k]["members"])),
                )
        seeds[best_s]["members"].append(r)

    # Re-classify each cluster's domain using all assigned members
    for sd in seeds:
        sd["domain"] = _classify_domain(sd["members"], by_ref, intent, board, analog_refs, hot_power_refs)

    # 2d. Merge tiny clusters & bound total room count to 2..MAX_AUTO_ROOMS
    target_max = min(MAX_AUTO_ROOMS, max(2, len(movable_refs) // 20))
    clusters = _merge_clusters(seeds, adj, by_ref, total_mov_area, max_rooms=target_max)
    specs = _clusters_to_specs(clusters, fixed_refs, adj, by_ref)
    if len(specs) < 2:
        return [], {}, inter_iso, "single_core"
    bridges = _detect_bridges(specs, sig_nets_by_ref, by_ref)
    return specs, bridges, inter_iso, "topology"


def _merge_clusters(
    clusters: list[dict[str, Any]],
    adj: dict[str, dict[str, float]],
    by_ref: dict[str, Footprint],
    total_mov_area: float,
    *,
    max_rooms: int,
) -> list[dict[str, Any]]:
    cur = [dict(c, members=sorted(set(c["members"]), key=model.natural_key)) for c in clusters if c["members"]]

    def _cut_weight(a: list[str], b: list[str]) -> float:
        sb = set(b)
        return sum(w for ra in a for nb, w in adj[ra].items() if nb in sb)

    def _c_area(c: dict[str, Any]) -> float:
        return sum(max(0.2, by_ref[r].courtyard_area) for r in c["members"])

    # Pass 1: absorb degenerate tiny clusters (< MIN_ROOM_PARTS or < MIN_ROOM_AREA_FRAC)
    changed = True
    while changed and len(cur) > 2:
        changed = False
        tiny_idx = None
        for idx, c in enumerate(cur):
            if len(c["members"]) < MIN_ROOM_PARTS or _c_area(c) < MIN_ROOM_AREA_FRAC * total_mov_area:
                tiny_idx = idx
                break
        if tiny_idx is None:
            break
        tc = cur[tiny_idx]
        cands = [i for i in range(len(cur)) if i != tiny_idx and _domains_compatible_for_merge(tc["domain"], cur[i]["domain"])]
        if not cands:
            cands = [i for i in range(len(cur)) if i != tiny_idx]
        best_j = max(cands, key=lambda j: (_cut_weight(tc["members"], cur[j]["members"]), -len(cur[j]["members"])))
        cur[best_j]["members"] = sorted(set(cur[best_j]["members"]) | set(tc["members"]), key=model.natural_key)
        cur.pop(tiny_idx)
        changed = True

    # Pass 2: greedily merge strongest-coupled compatible pair until len(cur) <= max_rooms
    while len(cur) > max_rooms:
        best_pair = None
        best_score = -1.0
        for i in range(len(cur)):
            for j in range(i + 1, len(cur)):
                if not _domains_compatible_for_merge(cur[i]["domain"], cur[j]["domain"]):
                    continue
                cw = _cut_weight(cur[i]["members"], cur[j]["members"])
                norm = math.sqrt(max(1, len(cur[i]["members"]) * len(cur[j]["members"])))
                sc = (cw + 0.05) / norm
                if sc > best_score:
                    best_score = sc
                    best_pair = (i, j)
        if best_pair is None:
            break
        i, j = best_pair
        # Keep larger cluster's name & domain
        if len(cur[j]["members"]) > len(cur[i]["members"]):
            i, j = j, i
        cur[i]["members"] = sorted(set(cur[i]["members"]) | set(cur[j]["members"]), key=model.natural_key)
        cur.pop(j)

    return cur


def _clusters_to_specs(
    clusters: list[dict[str, Any]],
    fixed_refs: list[str],
    adj: dict[str, dict[str, float]],
    by_ref: dict[str, Footprint],
) -> list[RoomSpec]:
    specs: list[RoomSpec] = []
    # Map each fixed connector/anchor to its strongest connected cluster(s)
    fixed_by_cluster: list[list[str]] = [[] for _ in clusters]
    for fr in fixed_refs:
        if not by_ref[fr].pads:
            continue
        ws = [sum(adj[fr].get(m, 0.0) for m in c["members"]) for c in clusters]
        mx = max(ws, default=0.0)
        if mx > 0.0:
            for ci, w in enumerate(ws):
                if w >= 0.70 * mx:
                    fixed_by_cluster[ci].append(fr)

    seen_names: set[str] = set()
    for ci, c in enumerate(clusters):
        base_name = str(c["name"])
        name = base_name
        k = 2
        while name in seen_names:
            name = f"{base_name}_{k}"
            k += 1
        seen_names.add(name)
        dom = str(c["domain"])
        bmode = "rigid" if dom in _RIGID_DOMAINS else "elastic"
        specs.append(RoomSpec(
            name=name,
            domain=dom,
            members=sorted(c["members"], key=model.natural_key),
            fixed_anchors=sorted(fixed_by_cluster[ci], key=model.natural_key),
            sheet=c.get("sheet"),
            boundary_mode=bmode,
            max_density=_DOMAIN_TARGET_DENSITY.get(dom, 0.50),
            confirmed=False,
        ))
    return specs


def _detect_bridges(
    specs: list[RoomSpec],
    sig_nets_by_ref: dict[str, set[str]],
    by_ref: dict[str, Footprint],
) -> dict[str, tuple[str, str]]:
    """Identify bridge components connecting substantially to two distinct rooms."""
    room_nets: dict[str, set[str]] = {}
    for sp in specs:
        ns: set[str] = set()
        for r in sp.members:
            ns.update(sig_nets_by_ref.get(r, ()))
        room_nets[sp.name] = ns

    bridges: dict[str, tuple[str, str]] = {}
    for sp in specs:
        for r in sp.members:
            fp = by_ref[r]
            if len(fp.pads) < 4:
                continue
            rnets = sig_nets_by_ref.get(r, set())
            if len(rnets) < 4:
                continue
            hits = []
            for other in specs:
                if other.name == sp.name:
                    continue
                shared = len(rnets & room_nets[other.name])
                if shared >= 2 and shared >= 0.30 * len(rnets):
                    hits.append((shared, other.name))
            if hits:
                hits.sort(key=lambda kv: (-kv[0], model.natural_key(kv[1])))
                a, b = sp.name, hits[0][1]
                bridges[r] = (a, b) if model.natural_key(a) <= model.natural_key(b) else (b, a)
    return bridges


def _harmonic_room_targets(
    specs: list[RoomSpec],
    board: Board,
    usable_poly: Polygon,
    adj: dict[str, dict[str, float]],
) -> list[tuple[float, float]]:
    """Solve the KxK force-equilibrium system anchored on fixed connectors to get monotonic flow targets."""
    k = len(specs)
    bx0, by0, bx1, by1 = usable_poly.bounds
    bcx, bcy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
    by_ref = {fp.ref: fp for fp in board.footprints}

    # Build inter-room signal coupling matrix W
    mem_sets = [set(sp.members) for sp in specs]
    w_mat = np.zeros((k, k), dtype=float)
    for i in range(k):
        for j in range(i + 1, k):
            cw = sum(w for ra in specs[i].members for nb, w in adj[ra].items() if nb in mem_sets[j])
            w_mat[i, j] = w_mat[j, i] = cw

    # Fixed anchor pulls + optional edge_affinity pulls
    a_mat = np.zeros((k, k), dtype=float)
    rhs_x = np.zeros(k, dtype=float)
    rhs_y = np.zeros(k, dtype=float)

    edge_pts = {
        "west": (bx0, bcy),
        "east": (bx1, bcy),
        "north": (bcx, by0),
        "south": (bcx, by1),
        "center": (bcx, bcy),
    }

    apull = np.zeros(k, dtype=float)
    anc_x = np.full(k, bcx, dtype=float)
    anc_y = np.full(k, bcy, dtype=float)

    for i, sp in enumerate(specs):
        diag = 0.0
        for j in range(k):
            if i != j and w_mat[i, j] > 0.0:
                diag += w_mat[i, j]
                a_mat[i, j] = -w_mat[i, j]
        # Pull toward connected fixed connectors / locked anchors (weighted strongly so edge I/O anchors rooms!)
        p_sum = 0.0
        px_sum = 0.0
        py_sum = 0.0
        for fr in sp.fixed_anchors:
            fp = by_ref.get(fr)
            if fp is None:
                continue
            cw = sum(adj[fr].get(m, 0.0) for m in sp.members)
            if cw <= 0.0:
                cw = 1.0
            pull = 3.0 * cw
            diag += pull
            rhs_x[i] += pull * fp.x
            rhs_y[i] += pull * fp.y
            p_sum += pull
            px_sum += pull * fp.x
            py_sum += pull * fp.y
        if sp.edge_affinity in edge_pts:
            ex, ey = edge_pts[sp.edge_affinity]
            pull = 12.0
            diag += pull
            rhs_x[i] += pull * ex
            rhs_y[i] += pull * ey
            p_sum += pull
            px_sum += pull * ex
            py_sum += pull * ey
        if p_sum > 0.0:
            apull[i] = p_sum
            anc_x[i] = px_sum / p_sum
            anc_y[i] = py_sum / p_sum
        # Tiny deterministic regularization toward board centroid (with tiny index break so collinear ties stay deterministic)
        eps = 0.05
        diag += eps
        rhs_x[i] += eps * (bcx + 1e-3 * (i - 0.5 * k))
        rhs_y[i] += eps * (bcy + 1e-3 * ((i % 2) - 0.5))
        a_mat[i, i] = diag

    xs = np.linalg.solve(a_mat, rhs_x)
    ys = np.linalg.solve(a_mat, rhs_y)

    # Guard against Dirichlet harmonic collapse when anchors sit on one edge or are symmetric/absent:
    # expand along the board's major flow axis using the normalized graph Laplacian Fiedler embedding,
    # oriented to agree with the fixed anchors' actual board positions.
    bw = max(1e-3, bx1 - bx0)
    bh = max(1e-3, by1 - by0)
    span_x = float(np.max(xs) - np.min(xs)) / bw if k >= 2 else 1.0
    span_y = float(np.max(ys) - np.min(ys)) / bh if k >= 2 else 1.0
    if k >= 2 and max(span_x, span_y) < 0.28:
        w_sym = w_mat.copy()
        np.fill_diagonal(w_sym, 0.0)
        # Ensure graph is strictly connected with deterministic tiny epsilon
        w_conn = w_sym + 1e-3 * (1.0 - np.eye(k))
        deg = np.sum(w_conn, axis=1)
        inv_sqrt = 1.0 / np.sqrt(np.maximum(deg, 1e-12))
        lap = np.eye(k) - (w_conn * inv_sqrt[:, None]) * inv_sqrt[None, :]
        # Tiny deterministic diagonal break so symmetric twin rooms (e.g. U5/U6) split deterministically
        for i in range(k):
            lap[i, i] += 1e-7 * (i + 1)
        _eigvals, eigvecs = np.linalg.eigh(lap)
        v1 = eigvecs[:, 1].copy()
        v2 = eigvecs[:, 2].copy() if k >= 3 else np.zeros(k, dtype=float)

        if bw >= 1.15 * bh:
            major = "x"
        elif bh >= 1.15 * bw:
            major = "y"
        else:
            # Square-ish board: align major axis with whichever axis has stronger anchor offset
            off_x = float(np.sum(apull * np.abs(anc_x - bcx))) / max(bw, 1e-3)
            off_y = float(np.sum(apull * np.abs(anc_y - bcy))) / max(bh, 1e-3)
            major = "x" if off_x >= off_y else "y"

        anc_maj = anc_x if major == "x" else anc_y
        anc_min = anc_y if major == "x" else anc_x
        c_maj = bcx if major == "x" else bcy
        c_min = bcy if major == "x" else bcx
        # If the 3rd Laplacian eigenvector separates anchored rooms from unanchored rooms along the
        # major axis more strongly than v1 (e.g., symmetric unanchored twin branches), assign it to major.
        corr1 = float(np.sum(apull * (anc_maj - c_maj) * v1))
        if k >= 3:
            corr_v2_maj = float(np.sum(apull * (anc_maj - c_maj) * v2))
            if abs(corr_v2_maj) > abs(corr1) + 1e-6:
                v1, v2 = v2, v1
                corr1 = corr_v2_maj
        # Orient Fiedler v1 so anchored rooms stay on their true anchor side of the board
        if corr1 < -1e-9 or (abs(corr1) <= 1e-9 and v1[0] > v1[-1]):
            v1 = -v1
        corr2 = float(np.sum(apull * (anc_min - c_min) * v2))
        if corr2 < -1e-9:
            v2 = -v2

        def _rescale(vec: np.ndarray, lo: float, hi: float) -> np.ndarray:
            vmin, vmax = float(np.min(vec)), float(np.max(vec))
            if vmax - vmin <= 1e-9:
                return np.full_like(vec, 0.5 * (lo + hi))
            return lo + ((vec - vmin) / (vmax - vmin)) * (hi - lo)

        if major == "x":
            xs = _rescale(v1, bx0 + 0.14 * bw, bx1 - 0.14 * bw)
            if k >= 3 and float(np.max(v2) - np.min(v2)) > 1e-4:
                ys = _rescale(v2, by0 + 0.30 * bh, by1 - 0.30 * bh)
        else:
            ys = _rescale(v1, by0 + 0.14 * bh, by1 - 0.14 * bh)
            if k >= 3 and float(np.max(v2) - np.min(v2)) > 1e-4:
                xs = _rescale(v2, bx0 + 0.30 * bw, bx1 - 0.30 * bw)

    return [(float(xs[i]), float(ys[i])) for i in range(k)]


def _split_polygon_by_area(poly: Polygon, axis: str, left_frac: float) -> tuple[Polygon, Polygon]:
    """Bisect ``poly`` cleanly along ``axis`` ('x' or 'y') so left piece has fraction ``left_frac`` of area."""
    x0, y0, x1, y1 = poly.bounds
    target_area = max(1e-3, min(0.999, left_frac)) * poly.area
    lo, hi = (x0, x1) if axis == "x" else (y0, y1)
    pad = 1.0
    for _ in range(26):
        mid = 0.5 * (lo + hi)
        clip = (
            shapely_box(x0 - pad, y0 - pad, mid, y1 + pad)
            if axis == "x"
            else shapely_box(x0 - pad, y0 - pad, x1 + pad, mid)
        )
        left = poly.intersection(clip)
        if left.area < target_area:
            lo = mid
        else:
            hi = mid
    cut = 0.5 * (lo + hi)
    if axis == "x":
        left_box = shapely_box(x0 - pad, y0 - pad, cut, y1 + pad)
        right_box = shapely_box(cut, y0 - pad, x1 + pad, y1 + pad)
    else:
        left_box = shapely_box(x0 - pad, y0 - pad, x1 + pad, cut)
        right_box = shapely_box(x0 - pad, cut, x1 + pad, y1 + pad)
    left_p = _largest_poly(poly.intersection(left_box))
    right_p = _largest_poly(poly.intersection(right_box))
    return left_p, right_p


def _largest_poly(geom) -> Polygon:
    polys = _iter_polys(geom)
    if not polys:
        return Polygon()
    return max(polys, key=lambda p: p.area)


def _guillotine_slice(
    poly: Polygon,
    indices: list[int],
    weights: list[float],
    targets: list[tuple[float, float]],
    out_polys: dict[int, Polygon],
    min_dims: list[float] | None = None,
) -> None:
    if len(indices) == 1:
        out_polys[indices[0]] = poly
        return
    x0, y0, x1, y1 = poly.bounds
    bw, bh = max(1e-3, x1 - x0), max(1e-3, y1 - y0)
    txs = [targets[i][0] for i in indices]
    tys = [targets[i][1] for i in indices]
    spread_x = (max(txs) - min(txs)) / bw
    spread_y = (max(tys) - min(tys)) / bh

    # Prefer cutting perpendicular to the dominant flow spread while keeping aspect ratio healthy
    if bw > 1.8 * bh:
        pref_axis = "x"
    elif bh > 1.8 * bw:
        pref_axis = "y"
    elif spread_x >= spread_y:
        pref_axis = "x"
    else:
        pref_axis = "y"

    def _plan_axis(axis: str) -> tuple[list[int], list[int], float, float]:
        order = sorted(indices, key=lambda i: (targets[i][0] if axis == "x" else targets[i][1], i))
        tot_w = sum(weights[i] for i in order)
        span = bw if axis == "x" else bh
        best_k = 1
        best_obj = -1e9
        acc = 0.0
        for k in range(1, len(order)):
            acc += weights[order[k - 1]]
            frac = acc / max(tot_w, 1e-6)
            if len(order) > 2 and (frac < 0.12 or frac > 0.88):
                continue
            coord_a = targets[order[k - 1]][0] if axis == "x" else targets[order[k - 1]][1]
            coord_b = targets[order[k]][0] if axis == "x" else targets[order[k]][1]
            gap = max(0.0, coord_b - coord_a) / span
            balance = 1.0 - abs(frac - 0.5)
            obj = 0.7 * gap + 0.3 * balance
            if obj > best_obj:
                best_obj = obj
                best_k = k
        l_idxs = order[:best_k]
        r_idxs = order[best_k:]
        l_frac = sum(weights[i] for i in l_idxs) / max(tot_w, 1e-6)
        min_l = max((min_dims[i] for i in l_idxs), default=6.5) if min_dims else 6.5
        min_r = max((min_dims[i] for i in r_idxs), default=6.5) if min_dims else 6.5
        if span >= min_l + min_r:
            l_frac = max(min_l / span, min(1.0 - min_r / span, l_frac))
        min_child_span = min(l_frac * span, (1.0 - l_frac) * span)
        return l_idxs, r_idxs, l_frac, min_child_span

    alt_axis = "y" if pref_axis == "x" else "x"
    l1, r1, f1, mc1 = _plan_axis(pref_axis)
    l2, r2, f2, mc2 = _plan_axis(alt_axis)
    req_min = max((min_dims[i] for i in indices), default=7.0) if min_dims else 7.0
    if mc1 < req_min and mc2 > mc1 + 0.5:
        axis, left_idxs, right_idxs, left_frac = alt_axis, l2, r2, f2
    else:
        axis, left_idxs, right_idxs, left_frac = pref_axis, l1, r1, f1

    left_p, right_p = _split_polygon_by_area(poly, axis, left_frac)
    if left_p.is_empty or right_p.is_empty:
        # Degenerate fallback: share parent polygon rather than producing an empty room
        for i in indices:
            out_polys[i] = poly
        return
    _guillotine_slice(left_p, left_idxs, weights, targets, out_polys, min_dims=min_dims)
    _guillotine_slice(right_p, right_idxs, weights, targets, out_polys, min_dims=min_dims)


def _member_fits_poly(fp: Footprint, poly: Polygon) -> bool:
    bx = fp.box()
    fw, fh = max(0.2, bx[2] - bx[0]), max(0.2, bx[3] - bx[1])
    px0, py0, px1, py1 = poly.bounds
    pw, ph = px1 - px0, py1 - py0
    return (fw <= pw + 0.2 and fh <= ph + 0.2) or (fh <= pw + 0.2 and fw <= ph + 0.2)


def partition_board_into_rooms(
    board: Board,
    specs: list[RoomSpec],
    fixed: set[str],
    bridges: dict[str, tuple[str, str]],
    inter_iso: dict[tuple[str, str], float],
    ic_aprons: dict[str, float],
    source: str,
    *,
    outline_margin_mm: float = 0.35,
) -> RoomPlan | None:
    """Partition board outline into area-budgeted, feasibility-verified room polygons."""
    if not specs:
        return None
    bpoly = legality.board_polygon(board)
    if bpoly is None or bpoly.is_empty:
        return None
    usable = _largest_poly(bpoly.buffer(-outline_margin_mm))
    if usable.is_empty or usable.area < 20.0:
        usable = bpoly

    by_ref = {fp.ref: fp for fp in board.footprints}
    adj, _ = _build_signal_graph(board)
    targets = _harmonic_room_targets(specs, board, usable, adj)

    # Map named KiCad rule areas for board_region_ref rooms
    ra_by_name: dict[str, Polygon] = {}
    for ra in board.rule_areas:
        rn = str(ra.get("name") or "")
        if rn and ra.get("polygons"):
            ps = [Polygon(ring).buffer(0) for ring in ra["polygons"] if len(ring) >= 3]
            if ps:
                u = _largest_poly(unary_union(ps).intersection(usable))
                if not u.is_empty:
                    ra_by_name[rn] = u

    out_polys: dict[int, Polygon] = {}
    remaining_indices: list[int] = []
    remaining_poly = usable
    for idx, sp in enumerate(specs):
        if sp.board_region_ref and sp.board_region_ref in ra_by_name:
            rp = ra_by_name[sp.board_region_ref]
            out_polys[idx] = rp
            diff = _largest_poly(remaining_poly.difference(rp))
            if not diff.is_empty and diff.area > 10.0:
                remaining_poly = diff
        else:
            remaining_indices.append(idx)

    # Compute area weights (courtyard + adaptive IC apron) / target_density and minimum child strip dims
    weights: list[float] = []
    mem_areas: list[float] = []
    min_dims: list[float] = []
    for sp in specs:
        m_area = 0.0
        eff_area = 0.0
        max_short = 0.0
        for r in sp.members:
            fp = by_ref[r]
            bx = fp.box()
            fw, fh = max(0.2, bx[2] - bx[0]), max(0.2, bx[3] - bx[1])
            max_short = max(max_short, min(fw, fh))
            ca = max(0.25, float(fp.courtyard_area))
            m_area += ca
            ap = ic_aprons.get(r, 0.0)
            if ap > 0.0:
                perim = 2.0 * max(0.5, fw + fh)
                eff_area += ca + ap * perim + 4.0 * ap * ap
            else:
                eff_area += ca
        mem_areas.append(m_area)
        weights.append(max(12.0, eff_area / max(0.25, sp.max_density)))
        min_dims.append(max(7.5, max_short + 1.8))

    if remaining_indices:
        _guillotine_slice(remaining_poly, remaining_indices, weights, targets, out_polys, min_dims=min_dims)

    # Apply physics-driven isolation corridor inset along shared boundaries of incompatible rooms
    warnings: list[str] = []
    for i in range(len(specs)):
        for j in range(i + 1, len(specs)):
            iso = _pair_isolation_mm(specs[i].domain, specs[j].domain, specs[i].name, specs[j].name, inter_iso)
            if iso <= 0.0:
                continue
            pi, pj = out_polys[i], out_polys[j]
            if pi.distance(pj) > iso:
                continue
            half = 0.5 * iso
            shrunk_i = _largest_poly(pi.difference(pj.buffer(half)))
            shrunk_j = _largest_poly(pj.difference(pi.buffer(half)))
            if not shrunk_i.is_empty and shrunk_i.area >= 1.15 * mem_areas[i]:
                out_polys[i] = shrunk_i
            if not shrunk_j.is_empty and shrunk_j.area >= 1.15 * mem_areas[j]:
                out_polys[j] = shrunk_j

    # Pre-solve feasibility proof (relax infeasible rigid rooms to elastic cleanly)
    room_geoms: list[RoomGeom] = []
    poly_by_name: dict[str, Polygon] = {}
    member_to_room: dict[str, str] = {}
    for idx, sp in enumerate(specs):
        poly = out_polys[idx]
        area = float(poly.area)
        m_area = mem_areas[idx]
        dens = m_area / max(area, 1e-6)
        eff_mode = sp.boundary_mode
        if eff_mode == "rigid":
            fits_all = all(_member_fits_poly(by_ref[r], poly) for r in sp.members)
            if area < 1.20 * m_area or not fits_all:
                eff_mode = "elastic"
                warnings.append(
                    f"relaxed rigid room '{sp.name}' to elastic (area={area:.1f} mm^2, members={m_area:.1f} mm^2, fits={fits_all})"
                )
        if dens > 0.85:
            warnings.append(f"room '{sp.name}' high density ({dens:.2f})")
        rg = RoomGeom(
            spec=sp,
            polygon=poly,
            rings=_poly_rings(poly),
            effective_mode=eff_mode,
            area_mm2=area,
            member_area_mm2=m_area,
            density=dens,
            target_xy=targets[idx],
        )
        room_geoms.append(rg)
        poly_by_name[sp.name] = poly
        for r in sp.members:
            member_to_room[r] = sp.name

    # Build shared corridor strip polygons for bridge components
    bridge_polys: dict[str, Polygon] = {}
    for ref, (ra, rb) in bridges.items():
        pa, pb = poly_by_name.get(ra), poly_by_name.get(rb)
        if pa is None or pb is None:
            continue
        seam = pa.buffer(2.5).intersection(pb.buffer(2.5)).intersection(usable)
        strip = _largest_poly(seam)
        if not strip.is_empty and strip.area >= 4.0:
            bridge_polys[ref] = strip

    return RoomPlan(
        rooms=room_geoms,
        member_to_room=member_to_room,
        bridge_refs=bridges,
        bridge_polys=bridge_polys,
        inter_isolation=inter_iso,
        ic_aprons=ic_aprons,
        source=source,
        warnings=warnings,
    )


def plan(
    board: Board,
    intent: dict | None,
    fixed: set[str],
    *,
    reserved_refs: set[str] | None = None,
) -> RoomPlan | None:
    """Build a complete deterministic ``RoomPlan`` (rooms + adaptive IC escape aprons) for ``board``."""
    ic_aprons = compute_ic_escape_aprons(board, fixed, intent, reserved_refs=reserved_refs)
    specs, bridges, inter_iso, source = infer_rooms(board, intent, fixed)
    if not specs:
        if not ic_aprons:
            return None
        return RoomPlan(
            rooms=[],
            member_to_room={},
            bridge_refs={},
            bridge_polys={},
            inter_isolation=inter_iso,
            ic_aprons=ic_aprons,
            source="apron_only",
        )
    return partition_board_into_rooms(board, specs, fixed, bridges, inter_iso, ic_aprons, source)


def seed_poses_in_rooms(
    pb,
    room_plan: RoomPlan,
    poses: list[tuple[float, float, int]],
) -> list[tuple[float, float, int]]:
    """Gently pull initial movable poses inside their assigned room polygon before S4/S5."""
    if not room_plan or not room_plan.rooms:
        return poses
    poly_by_name = {rg.spec.name: rg.polygon for rg in room_plan.rooms}
    out = list(poses)
    for idx, ref in enumerate(pb.refs):
        if pb.parts[idx][5]:
            continue  # fixed part
        target_poly = room_plan.bridge_polys.get(ref)
        if target_poly is None:
            rname = room_plan.member_to_room.get(ref)
            target_poly = poly_by_name.get(rname) if rname else None
        if target_poly is None or target_poly.is_empty:
            continue
        x, y, rot = out[idx]
        if not target_poly.contains(Point(x, y)):
            rep = target_poly.representative_point()
            # Deterministic spiral jitter around room interior point so members don't stack at one pixel
            ang = idx * 2.39996323
            rad = 0.35 * math.sqrt((idx % 12) + 1)
            cx = rep.x + rad * math.cos(ang)
            cy = rep.y + rad * math.sin(ang)
            if not target_poly.contains(Point(cx, cy)):
                cx, cy = rep.x, rep.y
            out[idx] = (float(cx), float(cy), rot)
    return out


def compile_room_terms(
    room_plan: RoomPlan,
    pb,
    ref_to_idx: dict[str, int],
    *,
    intent: dict | None = None,
) -> tuple[list[tuple[int, list[list[tuple[float, float]]], list[int], bool, float]], list[bool], list[tuple[int, int, float, float]]]:
    """Compile ``room_plan`` into Rust ``DomainTerm`` rows, ``domain_hard`` flags, and inter-room repulsions.

    - Rigid isolation rooms (HV, RF, confirmed user rooms, ROOM_* rule areas) lock ALL members inside
      their polygon with ``hard=True`` (``w=45.0``).
    - Elastic functional flow rooms guide macro ICs / converters / multi-pin devices (``>= 6`` pads)
      with calibrated elastic weight ``w=6.0`` while leaving 2-pin passives/decaps free to hug their
      target IC pins with zero cross-wall fighting. Symmetric unanchored twin rooms share the union
      of their polygons so SA can swap branches to untwist wide buses.
    """
    d_terms: list[tuple[int, list[list[tuple[float, float]]], list[int], bool, float]] = []
    d_hard: list[bool] = []
    repulsions: list[tuple[int, int, float, float]] = []
    if not room_plan or not room_plan.rooms:
        return d_terms, d_hard, repulsions

    existing_parts_with_domain = {t[0] for t in pb.domain_terms}
    parts_meta = (intent or {}).get("parts") or {}
    _pwr_roles = frozenset({"converter_ic", "converter_inductor", "converter_diode", "power_switch"})

    # Detect symmetric unanchored elastic twin rooms of the same domain (e.g. twin port buffers U5/U6)
    # so both share their combined union polygon while still seeding into distinct sub-quadrants.
    twin_rings: dict[str, list[list[tuple[float, float]]]] = {}
    n_rooms = len(room_plan.rooms)
    for i in range(n_rooms):
        ra = room_plan.rooms[i]
        if ra.effective_mode != "elastic" or ra.spec.fixed_anchors or ra.spec.name in twin_rings:
            continue
        for j in range(i + 1, n_rooms):
            rb = room_plan.rooms[j]
            if rb.effective_mode != "elastic" or rb.spec.fixed_anchors or rb.spec.name in twin_rings:
                continue
            if ra.spec.domain != rb.spec.domain:
                continue
            if ra.polygon.distance(rb.polygon) > 0.5:
                continue
            na, nb = max(1, len(ra.spec.members)), max(1, len(rb.spec.members))
            if min(na, nb) / max(na, nb) >= 0.70:
                u_rings = _poly_rings(unary_union([ra.polygon, rb.polygon]))
                if u_rings:
                    twin_rings[ra.spec.name] = u_rings
                    twin_rings[rb.spec.name] = u_rings
                    break

    for rg in room_plan.rooms:
        is_hard = rg.effective_mode == "rigid"
        w = 45.0 if is_hard else 6.0
        eff_rings = rg.rings if is_hard else twin_rings.get(rg.spec.name, rg.rings)
        if not eff_rings:
            continue
        for ref in rg.spec.members:
            idx = ref_to_idx.get(ref)
            if idx is None or pb.parts[idx][5] or idx in existing_parts_with_domain:
                continue
            fp = pb.board.fp(ref)
            if not is_hard:
                role = ((parts_meta.get(ref, {}).get("role") or {}).get("value")) or ""
                is_macro = len(fp.pads) >= 6 or (rg.spec.domain == "power_switching" and role in _pwr_roles)
                if not is_macro:
                    continue
            if ref in room_plan.bridge_polys:
                b_rings = _poly_rings(room_plan.bridge_polys[ref])
                if b_rings:
                    d_terms.append((idx, b_rings, [], True, 14.0 if is_hard else 6.0))
                    d_hard.append(False)
                    continue
            d_terms.append((idx, eff_rings, [], True, w))
            d_hard.append(is_hard)

    # Add IC-to-IC repulsions only between strongly incompatible domains (HV or RF-vs-switching >= 2.0 mm);
    # never repel signal-coupled analog/digital ICs (e.g. MCU-to-DAC or USB-to-FPGA parallel buses).
    for i in range(len(room_plan.rooms)):
        ra = room_plan.rooms[i]
        for j in range(i + 1, len(room_plan.rooms)):
            rb = room_plan.rooms[j]
            iso = _pair_isolation_mm(ra.spec.domain, rb.spec.domain, ra.spec.name, rb.spec.name, room_plan.inter_isolation)
            if iso < 2.0:
                continue
            ics_a = [ref_to_idx[r] for r in ra.spec.members if r in ref_to_idx and len(pb.board.fp(r).pads) >= 8]
            ics_b = [ref_to_idx[r] for r in rb.spec.members if r in ref_to_idx and len(pb.board.fp(r).pads) >= 8]
            for ia in ics_a[:4]:
                for ib in ics_b[:4]:
                    if not (pb.parts[ia][5] and pb.parts[ib][5]):
                        repulsions.append((ia, ib, round(iso + 4.0, 2), 6.0))

    return d_terms, d_hard, repulsions
