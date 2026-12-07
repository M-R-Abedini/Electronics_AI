# SPDX-License-Identifier: MIT
"""Compile placement-only macros into compound solver parts."""

from __future__ import annotations

import math
from dataclasses import replace

from shapely import STRtree
from shapely.geometry import LineString
from shapely.ops import unary_union

from ..eval.legality import board_polygon, check, courtyard_polygon, rule_area_polygons
from ..eval.metrics import critical_loops_intent, crossings
from ..geometry import box_overlap_area, rotate, rotated_box, transform
from ..ir import Board, is_ground_net
from ..macro import Macro, MacroPart, Port, Transform, instantiate, to_local
from .problem import PlaceProblem


def compile_macros(pb: PlaceProblem, poses: list, groups: dict[int, list[int]]) -> dict[int, Macro]:
    """Keep disjoint same-side groups whose seed courtyards already fit together."""
    result = {}
    pads_by_net = pb.board.net_pads()
    classes = {c.name: c for c in pb.board.netclasses}
    rules = {net.name: classes.get(net.netclass) for net in pb.board.nets}
    clearance = max(0.0, pb.board.rules.get("courtyard_clearance", 0.0)) / 2
    used: set[int] = set()
    roots = set(groups)

    def bounds(i):
        px, py, pr = poses[i]
        a, b, c, d = pb.parts[i][:4]
        return rotated_box((a - clearance, b - clearance, c + clearance, d + clearance), (px, py), pr * 90)

    for root, members in sorted(groups.items()):
        if pb.parts[root][5] or pb.board.fp(pb.refs[root]).side != pb.sides[pb.refs[root]]:
            continue
        x, y, r = poses[root]
        side = pb.sides[pb.refs[root]]
        frame = Transform(x, y, r * 90, side)
        accepted = [root]
        boxes = [bounds(root)]
        for i in members:
            ref = pb.refs[i]
            fp = pb.board.fp(ref)
            if (i in roots or i in used or pb.parts[i][5] or pb.sides[ref] != side or fp.side != side or not fp.uuid):
                continue
            candidate_box = bounds(i)
            if any(box_overlap_area(candidate_box, other) > 1e-8 for other in boxes):
                continue
            boxes.append(candidate_box)
            accepted.append(i)
        if len(accepted) < 2 or not pb.board.fp(pb.refs[root]).uuid:
            continue
        parts = []
        for i in accepted:
            ref = pb.refs[i]
            px, py, pr = poses[i]
            lx, ly = to_local((px, py), frame, False)
            parts.append(MacroPart(ref, pb.board.fp(ref).uuid, lx, ly, (pr - r) * 90, "same"))
        macro = Macro(f"placement:{pb.refs[root]}", side, pb.board.layer_count, parts)
        by_ref = {p.ref: p for p in parts}
        nets = {n for ref in by_ref for n in pb.board.fp(ref).nets}
        for net in sorted(nets):
            pads = pads_by_net[net]
            if is_ground_net(net) or not any(fp.ref not in by_ref for fp, _ in pads):
                continue
            rule = rules.get(net) or classes.get("Default")
            if not rule or rule.track_width <= 0:
                continue
            candidates = [transform(pad.local, (part.x, part.y), part.rotation)
                          for fp, pad in pads if (part := by_ref.get(fp.ref))]
            if candidates:
                px, py = max(candidates, key=lambda p: (math.hypot(*p), p))
                width = rule.track_width + 2 * max(0.0, rule.clearance)
                macro.ports.append(Port(net, "pad", f"{side}.Cu", px, py,
                                        math.degrees(math.atan2(-py, px)) % 360, width))
        result[root] = macro
        used.update(accepted)
    return result


def compile_array_macros(pb: PlaceProblem, intent: dict | None) -> dict[int, Macro]:
    """Compile declared ``intent['arrays']`` (row/column/grid + optional paired_refs) into rigid rotatable Macros."""
    if not intent or not intent.get("arrays"):
        return {}
    from ..intent import model as _im

    by_ref = {ref: i for i, ref in enumerate(pb.refs)}
    result: dict[int, Macro] = {}
    used: set[int] = set()
    for claim in intent.get("arrays", []):
        if not _im.is_hard(claim):
            continue
        val = claim.get("value") or {}
        refs_main = [r for r in val.get("refs", ()) if r in by_ref]
        paired = [r for r in (val.get("paired_refs") or ()) if r in by_ref]
        if len(refs_main) < 2:
            continue
        all_refs = refs_main + paired
        idxs = [by_ref[r] for r in all_refs]
        if any(pb.parts[i][5] or i in used for i in idxs):
            continue
        sides = {pb.sides[r] for r in all_refs}
        if len(sides) != 1:
            continue
        side = next(iter(sides))
        if any(pb.board.fp(r).side != side or not pb.board.fp(r).uuid for r in all_refs):
            continue
        rot_deg = float(val.get("orientation_deg", 0))
        kind = val.get("kind", "column")
        # Default pitches derived from member courtyard sizes + 0.45 mm IPC-7351 spacing if unspecified
        boxes_main = [rotated_box(pb.parts[by_ref[r]][:4], (0.0, 0.0), rot_deg) for r in refs_main]
        max_w = max(b[2] - b[0] for b in boxes_main)
        max_h = max(b[3] - b[1] for b in boxes_main)
        pitch = float(val.get("pitch_mm") or (round(max_h + 0.55, 2) if kind == "column" else round(max_w + 0.55, 2)))
        if paired:
            boxes_pair = [rotated_box(pb.parts[by_ref[r]][:4], (0.0, 0.0), rot_deg) for r in paired]
            pw = max(b[2] - b[0] for b in boxes_pair)
            ph = max(b[3] - b[1] for b in boxes_pair)
            pair_pitch = float(val.get("pair_pitch_mm") or (
                round(0.5 * (max_w + pw) + 0.65, 2) if kind == "column" else round(0.5 * (max_h + ph) + 0.65, 2)
            ))
        else:
            pair_pitch = 0.0

        cols = int(val.get("cols") or (len(refs_main) if kind == "row" else 1 if kind == "column" else math.ceil(math.sqrt(len(refs_main)))))
        parts: list[MacroPart] = []
        for idx_m, r in enumerate(refs_main):
            if kind == "row":
                lx, ly = idx_m * pitch, 0.0
            elif kind == "column":
                lx, ly = 0.0, idx_m * pitch
            else:
                rr, cc = divmod(idx_m, cols)
                lx, ly = cc * pitch, rr * pitch
            parts.append(MacroPart(r, pb.board.fp(r).uuid, round(lx, 4), round(ly, 4), rot_deg, "same"))
            if idx_m < len(paired):
                pr = paired[idx_m]
                px = lx + pair_pitch if kind != "row" else lx
                py = ly if kind != "row" else ly + pair_pitch
                parts.append(MacroPart(pr, pb.board.fp(pr).uuid, round(px, 4), round(py, 4), rot_deg, "same"))

        root = by_ref[refs_main[0]]
        result[root] = Macro(f"array:{val['name']}", side, pb.board.layer_count, parts)
        used.update(idxs)
    return result


def collapse(pb: PlaceProblem, macros: dict[int, Macro]) -> tuple[PlaceProblem, list[int]]:
    by_ref = {ref: i for i, ref in enumerate(pb.refs)}
    owner = {by_ref[part.ref]: (root, part) for root, macro in macros.items() for part in macro.parts}
    retained = [i for i in range(len(pb.parts)) if i not in owner or i in macros]
    indexes = {i: j for j, i in enumerate(retained)}
    parts = [pb.parts[i] for i in retained]
    sub_rects = [list(pb.sub_rects[i]) if i < len(pb.sub_rects) else [] for i in retained]
    cavity_eligible = [pb.cavity_eligible[i] if i < len(pb.cavity_eligible) else True for i in retained]
    outline_locals = [pb.outline_locals[i] if i < len(pb.outline_locals) else pb.parts[i][:4] for i in retained]
    obstacle_locals = [pb.obstacle_locals[i] if i < len(pb.obstacle_locals) else pb.parts[i][:4] for i in retained]
    opp_locals = [pb.opp_locals[i] if i < len(pb.opp_locals) else None for i in retained]
    for root, macro in macros.items():
        boxes = [rotated_box(pb.parts[by_ref[p.ref]][:4], (p.x, p.y), p.rotation) for p in macro.parts]
        bounds = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
        out_boxes = [
            rotated_box(
                pb.outline_locals[by_ref[p.ref]] if by_ref[p.ref] < len(pb.outline_locals) else pb.parts[by_ref[p.ref]][:4],
                (p.x, p.y), p.rotation,
            )
            for p in macro.parts
        ]
        out_bounds = (
            min(b[0] for b in out_boxes), min(b[1] for b in out_boxes),
            max(b[2] for b in out_boxes), max(b[3] for b in out_boxes),
        )
        obs_boxes = [
            rotated_box(
                pb.obstacle_locals[by_ref[p.ref]] if by_ref[p.ref] < len(pb.obstacle_locals) else pb.parts[by_ref[p.ref]][:4],
                (p.x, p.y), p.rotation,
            )
            for p in macro.parts
        ]
        obs_bounds = (
            min(b[0] for b in obs_boxes), min(b[1] for b in obs_boxes),
            max(b[2] for b in obs_boxes), max(b[3] for b in obs_boxes),
        )
        r_idx = indexes[root]
        parts[r_idx] = (*bounds, *pb.parts[root][4:])
        # PR 2B: preserve exact member sub_rects so L/T-shaped floating macros do not inflate into
        # bloated solid rectangles (allows concave neighbor nesting and L-shaped board-corner fitting).
        macro_subs: list[tuple[float, float, float, float]] = []
        for p in macro.parts:
            m_i = by_ref[p.ref]
            m_subs = pb.sub_rects[m_i] if m_i < len(pb.sub_rects) and pb.sub_rects[m_i] else [pb.parts[m_i][:4]]
            for sr in m_subs:
                macro_subs.append(rotated_box(sr, (p.x, p.y), p.rotation))
        sub_rects[r_idx] = macro_subs
        outline_locals[r_idx] = out_bounds
        obstacle_locals[r_idx] = obs_bounds
        cavity_eligible[r_idx] = all(
            pb.cavity_eligible[by_ref[p.ref]] if by_ref[p.ref] < len(pb.cavity_eligible) else True
            for p in macro.parts
        )
        opp_boxes = [
            rotated_box(opp, (p.x, p.y), p.rotation)
            for p in macro.parts
            if by_ref[p.ref] < len(pb.opp_locals) and (opp := pb.opp_locals[by_ref[p.ref]]) is not None
        ]
        opp_locals[r_idx] = (
            (min(b[0] for b in opp_boxes), min(b[1] for b in opp_boxes),
             max(b[2] for b in opp_boxes), max(b[3] for b in opp_boxes))
            if opp_boxes else None
        )
    pins = []
    for i, x, y in pb.pins:
        if i in owner:
            root, part = owner[i]
            x, y = transform((x, y), (part.x, part.y), part.rotation)
            i = root
        pins.append((indexes[i], x, y))

    def _remap(idx: int) -> int:
        return indexes[owner[idx][0]] if idx in owner else indexes[idx]

    reg_groups = [pb.reg_groups[i] if i < len(pb.reg_groups) else 0 for i in retained]
    reg_axis_exempt = [pb.reg_axis_exempt[i] if i < len(pb.reg_axis_exempt) else False for i in retained]
    front_blockers = [pb.front_blockers[i] if i < len(pb.front_blockers) else False for i in retained]
    # Keep each macro's anchor front_blocker status (False for IC/Buck/LDO/Crystal anchors):
    # inheriting True from an absorbed 0402 load cap or feedback resistor would make the entire
    # multi-part macro penalized by every neighboring IC's escape front zones.

    polarity_terms = []
    for part_i, sig_p, gnd_p, targets, w in pb.polarity_terms:
        if part_i in owner:
            continue
        new_targets = []
        for ic_p, nx, ny in targets:
            orig_ic = pb.pins[ic_p][0]
            if orig_ic in owner:
                _, mp = owner[orig_ic]
                nx, ny = rotate(nx, ny, mp.rotation)
            new_targets.append((ic_p, nx, ny))
        if new_targets:
            polarity_terms.append((indexes[part_i], sig_p, gnd_p, new_targets, w))

    chain_terms = []
    for parts_seq, hops, w, rf_inline in pb.chain_terms:
        mapped_seq: list[int] = []
        for p_idx in parts_seq:
            np_idx = _remap(p_idx)
            if not mapped_seq or mapped_seq[-1] != np_idx:
                mapped_seq.append(np_idx)
        if len(mapped_seq) >= 3 and len(set(mapped_seq)) == len(mapped_seq):
            mapped_hops = [
                (pa_pin, pb_pin)
                for pa_pin, pb_pin in hops
                if pins[pa_pin][0] != pins[pb_pin][0]
            ]
            chain_terms.append((mapped_seq, mapped_hops, w, rf_inline))

    matched_pairs = []
    for pa, pb_idx, anc, w, max_sep in pb.matched_pairs:
        if pa in owner or pb_idx in owner:
            continue
        new_pa, new_pb = indexes[pa], indexes[pb_idx]
        new_anc = _remap(anc) if anc is not None else None
        if new_anc in (new_pa, new_pb):
            new_anc = None
        matched_pairs.append((new_pa, new_pb, new_anc, w, max_sep))

    front_zones = []
    for ic_i, fx0, fy0, fx1, fy1, exempt, w in pb.front_zones:
        if ic_i in owner:
            root, mp = owner[ic_i]
            fx0, fy0, fx1, fy1 = rotated_box((fx0, fy0, fx1, fy1), (mp.x, mp.y), mp.rotation)
            new_ic = indexes[root]
        else:
            new_ic = indexes[ic_i]
        new_exempt = sorted({_remap(ep) for ep in exempt})
        front_zones.append((new_ic, fx0, fy0, fx1, fy1, new_exempt, w))

    via_gap_terms = [
        (indexes[part_i], sig_p, gnd_p, pdist, rad, w)
        for part_i, sig_p, gnd_p, pdist, rad, w in pb.via_gap_terms
        if part_i not in owner
    ]

    part_heights = [pb.part_heights[i] if i < len(pb.part_heights) else 0.0 for i in retained]
    for root, macro in macros.items():
        r_idx = indexes[root]
        part_heights[r_idx] = max(
            (pb.part_heights[by_ref[p.ref]] for p in macro.parts if by_ref[p.ref] < len(pb.part_heights)),
            default=0.0,
        )

    domain_terms = []
    domain_hard = []
    for dt_idx, (part_i, rings, t_pins, inc_center, w) in enumerate(pb.domain_terms):
        if part_i not in owner or part_i in macros:
            domain_terms.append((indexes[part_i], rings, t_pins, inc_center, w))
            domain_hard.append(pb.domain_hard[dt_idx] if dt_idx < len(pb.domain_hard) else False)

    rep_merged: dict[tuple[int, int], tuple[float, float]] = {}
    for pa_i, pb_i, min_d, w in pb.repulsions:
        na, nb = _remap(pa_i), _remap(pb_i)
        if na == nb:
            continue
        key = (na, nb) if na < nb else (nb, na)
        prev = rep_merged.get(key)
        if prev is None:
            rep_merged[key] = (float(min_d), float(w))
        else:
            rep_merged[key] = (max(prev[0], float(min_d)), max(prev[1], float(w)))
    repulsions = [(a, b, d, w) for (a, b), (d, w) in sorted(rep_merged.items())]

    seen_clusters: set[tuple[int, ...]] = set()
    clusters: list[list[int]] = []
    for grp in pb.clusters:
        mapped = list(dict.fromkeys(_remap(i) for i in grp))
        if len(mapped) < 2:
            continue
        ckey = tuple(mapped)
        if ckey not in seen_clusters:
            seen_clusters.add(ckey)
            clusters.append(mapped)

    affinities = [
        (grp, w) for grp, w in pb.affinities
        if len({pins[p][0] for p in grp}) >= 2
    ]

    return replace(
        pb, parts=parts, pins=pins, affinities=affinities, refs=[pb.refs[i] for i in retained],
        sub_rects=sub_rects, cavity_eligible=cavity_eligible,
        outline_locals=outline_locals, obstacle_locals=obstacle_locals, opp_locals=opp_locals,
        reg_groups=reg_groups, reg_axis_exempt=reg_axis_exempt,
        polarity_terms=polarity_terms, chain_terms=chain_terms,
        matched_pairs=matched_pairs, front_zones=front_zones,
        front_blockers=front_blockers, via_gap_terms=via_gap_terms,
        part_heights=part_heights, domain_terms=domain_terms, domain_hard=domain_hard,
        clusters=clusters, repulsions=repulsions,
    ), retained


def expand(pb: PlaceProblem, poses: list, retained: list[int], macros: dict[int, Macro]) -> list:
    out = pb.poses()
    indexes = {ref: i for i, ref in enumerate(pb.refs)}
    for i, pose in zip(retained, poses, strict=True):
        out[i] = pose
        if i in macros:
            x, y, r = pose
            for part in instantiate(macros[i], Transform(x, y, r * 90, macros[i].home_side)).poses.values():
                out[indexes[part["ref"]]] = (part["x"], part["y"], round(part["rotation"] / 90) % 4)
    return out


def corridors(board: Board, macros: dict[int, Macro]) -> dict:
    """Audit straight projected corridors between same-side macro ports."""
    groups = {p.ref: m.template for m in macros.values() for p in m.parts}
    shapes = [(fp, shape) for fp in board.footprints if (shape := courtyard_polygon(fp)) is not None]
    tree = STRtree([shape for _, shape in shapes])
    outline = board_polygon(board)
    layer_names = {layer.name: layer.canonical for layer in board.copper_layers}
    keepouts = {side: unary_union([poly for area in board.rule_areas
                                  if area["keepout"].get("tracks") and any(
                                      layer_names.get(layer, layer) == f"{side}.Cu" for layer in area["layers"])
                                  for poly in rule_area_polygons(area)]) for side in ("F", "B")}
    by_net = {}
    for macro in macros.values():
        anchor = board.fp(macro.parts[0].ref)
        instance = instantiate(macro, Transform(anchor.x, anchor.y, anchor.rotation, anchor.side))
        for port in instance.ports:
            by_net.setdefault((port.net, anchor.side), []).append((macro.template, port))
    rows = []
    for (net, side), local in sorted(by_net.items()):
        if len(local) != 2:
            continue
        (a, p1), (b, p2) = local
        width = max(p1.min_channel_mm, p2.min_channel_mm)
        strip = LineString(((p1.x, p1.y), (p2.x, p2.y))).buffer(width / 2)
        blocked = sorted({shapes[i][0].ref for i in tree.query(strip, predicate="intersects")
                          if shapes[i][0].side == side and groups.get(shapes[i][0].ref) not in (a, b)})
        rows.append({"net": net, "side": side, "blocks": [a, b], "width_mm": width,
                     "endpoints_mm": [[p1.x, p1.y], [p2.x, p2.y]],
                     "blocked_by": blocked, "track_keepout": strip.intersects(keepouts[side]),
                     "outside_outline": outline is None or not outline.covers(strip)})
    return {"total": len(rows), "clear": sum(not (r["blocked_by"] or r["outside_outline"] or r["track_keepout"])
                                             for r in rows), "rows": rows}


def _corridor_objective(audit: dict) -> tuple[set[tuple], int]:
    clear = set()
    blockers = 0
    for row in audit["rows"]:
        if row["track_keepout"] or row["outside_outline"]:
            continue
        if row["blocked_by"]:
            blockers += len(row["blocked_by"])
        else:
            clear.add((row["net"], row["side"], *row["blocks"]))
    return clear, blockers


def clear_blockers(board: Board, macros: dict[int, Macro], fixed: set[str], intent: dict, audit: dict,
                   *, max_trials: int) -> tuple[Board, dict]:
    """Improve the blocked-corridor objective with bounded moves of independent footprints."""
    original_clear = audit["clear"]
    protected = fixed | {p.ref for macro in macros.values() for p in macro.parts}
    refs = sorted({ref for row in audit["rows"] if not (row["track_keepout"] or row["outside_outline"])
                   for ref in row["blocked_by"]} - protected)
    if not refs:
        return board, {**audit, "before_clear": original_clear, "trials": 0, "moved": []}
    board = board.copy()
    tail = critical_loops_intent(board, intent)["resolved_decap_pin_distance"]
    cross = crossings(board)["count"]
    clear, blockers = _corridor_objective(audit)
    before_blockers = blockers
    trials, moved = 0, []
    for ref in refs:
        fp = board.fp(ref)
        x, y = fp.position
        width = max((row["width_mm"] for row in audit["rows"] if ref in row["blocked_by"]), default=0)
        if not width:
            continue
        x0, y0, x1, y1 = fp.box()
        step = max(width, min(x1 - x0, y1 - y0) / 2)
        for dx, dy in ((step, 0), (-step, 0), (0, step), (0, -step),
                       (2 * step, 0), (-2 * step, 0), (0, 2 * step), (0, -2 * step)):
            if trials >= max_trials:
                break
            trials += 1
            fp.x, fp.y = round(x + dx, 4), round(y + dy, 4)
            proposed = corridors(board, macros)
            next_clear, next_blockers = _corridor_objective(proposed)
            improves = clear <= next_clear and (clear != next_clear or next_blockers < blockers)
            if improves and not any(not f.fixed for f in check(board, fixed=fixed)):
                distance = critical_loops_intent(board, intent)["resolved_decap_pin_distance"]
                next_cross = crossings(board)["count"]
                if (distance["n"] >= tail["n"] and distance.get("p90_mm", math.inf) <= tail.get("p90_mm", math.inf)
                        and next_cross <= cross):
                    audit, tail, cross = proposed, distance, next_cross
                    clear, blockers = next_clear, next_blockers
                    moved.append(ref)
                    break
            fp.x, fp.y = x, y
        if trials >= max_trials:
            break
    return board, {**audit, "before_clear": original_clear, "before_blockers": before_blockers,
                   "after_blockers": blockers, "trials": trials, "moved": moved}
