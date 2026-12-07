# SPDX-License-Identifier: MIT
"""Seed electrical blocks using pad affinities before placing independent parts."""

from __future__ import annotations

import math

from ..eval.metrics import board_utilization
from ..geometry import rotated_box
from ..intent import model
from .problem import PlaceProblem, _rot90

# PR 2B: only these 3 electrical block kinds compile into floating rotatable rigid macros.
# ESD ports and general decap groups remain free so SA + decap.refine can pack around connectors/ICs.
RIGID_MACRO_KINDS: frozenset[str] = frozenset({"converter", "linear_regulator", "crystal"})

_ROLE_SEED_PRIORITY: dict[str, int] = {
    "converter_inductor": 0,
    "converter_diode": 1,
    "regulator_input_cap": 2,
    "regulator_output_cap": 2,
    "crystal_load_cap": 3,
    "crystal_aux": 4,
    "converter_control": 5,
}


def has_rigid_macro_candidates(intent: dict | None) -> bool:
    """True when ``intent['blocks']`` has at least one qualifying Buck/LDO/Crystal macro block."""
    if not intent:
        return False
    parts_meta = intent.get("parts") or {}
    for claim in intent.get("blocks", []):
        if model.is_uncertain(claim):
            continue
        block = claim.get("value") or {}
        kind = block.get("kind")
        if kind not in RIGID_MACRO_KINDS:
            continue
        anchor = block.get("anchor")
        if not anchor or len(block.get("members") or ()) < 2:
            continue
        if kind == "crystal":
            anc_role = ((parts_meta.get(anchor) or {}).get("role") or {}).get("value")
            if anc_role != "crystal":
                continue
        return True
    return False


def seed(
    pb: PlaceProblem,
    intent: dict,
    start: list[tuple[float, float, int]],
    *,
    groups: dict | None = None,
    allowed_kinds: frozenset[str] | None = None,
    density_adaptive_gap: bool = False,
) -> tuple[list, list[int], int]:
    poses = list(start)
    by_ref = {ref: i for i, ref in enumerate(pb.refs)}
    parts_meta = (intent or {}).get("parts") or {}
    links: dict[int, list] = {}
    for pins, weight in pb.affinities:
        links.setdefault(pb.pins[pins[0]][0], []).append((pins, weight))
    owners = {}
    anchors = set()
    for claim in intent.get("blocks", []):
        if model.is_uncertain(claim):
            continue
        block = claim["value"]
        kind = block.get("kind")
        if allowed_kinds is not None and kind not in allowed_kinds:
            continue
        anchor_ref = block.get("anchor")
        if allowed_kinds is not None and kind == "crystal":
            anc_role = ((parts_meta.get(anchor_ref) or {}).get("role") or {}).get("value")
            if anc_role != "crystal":
                # Keep MCU/IC separate from its crystal; only anchor the crystal + load-cap assembly.
                continue
        root = by_ref.get(anchor_ref)
        if root is None:
            continue
        anchors.add(root)
        for ref in block["members"]:
            index = by_ref.get(ref)
            if index is not None and index != root and index in links and not pb.parts[index][5]:
                owners.setdefault(index, set()).add(root)

    def pad_at(pin, pose):
        _, lx, ly = pb.pins[pin]
        x, y, rotation = pose
        dx, dy = _rot90(lx, ly, rotation)
        return x + dx, y + dy

    cy_clr = max(0.0, float(pb.board.rules.get("courtyard_clearance") or 0.0))
    if density_adaptive_gap:
        util = float(board_utilization(pb.board).get("max_side_utilization") or 0.0)
        # 0.05..0.40 mm for sparse boards (util < 0.45); tight 0.05 mm on dense boards (util >= 0.45).
        raw_gap = 0.05 if util >= 0.45 else round(min(0.40, 0.05 + 0.35 * (0.45 - util) / 0.45), 3)
        gap_mm = max(raw_gap, cy_clr + 0.02)
        shifts = (0.0, 0.5, -0.5, 1.0, -1.0, 1.8, -1.8, 2.6, -2.6)
        box_pad = max(0.04, cy_clr / 2.0 + 0.01)
    else:
        gap_mm = 0.2
        shifts = (0.0, 0.8, -0.8, 1.6, -1.6, 2.4, -2.4)
        box_pad = 0.04

    placed = set(anchors) | {i for i, part in enumerate(pb.parts) if part[5]}

    def world_boxes(idx: int, pose: tuple[float, float, int]) -> list[tuple[float, float, float, float]]:
        subs = pb.sub_rects[idx] if idx < len(pb.sub_rects) and pb.sub_rects[idx] else [pb.parts[idx][:4]]
        out = []
        for b_local in subs:
            x0, y0, x1, y1 = rotated_box(b_local, pose[:2], pose[2] * 90)
            out.append((x0 - box_pad, y0 - box_pad, x1 + box_pad, y1 + box_pad))
        return out

    def _role_of(idx: int) -> str:
        return str(((parts_meta.get(pb.refs[idx]) or {}).get("role") or {}).get("value") or "")

    # For floating rigid macros (allowed_kinds is set), synthesize each macro in its own clean
    # local frame so unrelated fixed parts or other floating macros at _greedy_start cannot
    # collide with or pull members away from their electrical anchor.
    if allowed_kinds is not None:
        ordered: list[int] = []
        by_root: dict[int, list[int]] = {}
        for idx, roots in owners.items():
            if len(roots) == 1 and idx not in placed:
                by_root.setdefault(next(iter(roots)), []).append(idx)
        for owner_root, raw_members in sorted(by_root.items()):
            side_r = int(pb.parts[owner_root][4])
            same_side = [i for i in raw_members if int(pb.parts[i][4]) == side_r]
            if not same_side:
                continue
            # Anchor at its own current pose; seed members strictly around owner_root + macro peers.
            macro_placed: set[int] = {owner_root}
            macro_boxes = list(world_boxes(owner_root, poses[owner_root]))
            inductor_pts: list[tuple[float, float]] = []
            rem = list(same_side)
            rem.sort(key=lambda idx: (_ROLE_SEED_PRIORITY.get(_role_of(idx), 6), idx))
            while rem:
                progressed = False
                for i in list(rem):
                    # Keep ONLY affinities pointing into this macro's already-placed parts.
                    intra_group = []
                    for pins, weight in links[i]:
                        targets = [p for p in pins[1:] if pb.pins[p][0] in macro_placed]
                        if targets:
                            intra_group.append(([pins[0], *targets], weight))
                    if not intra_group:
                        continue
                    role_i = _role_of(i)
                    # Prefer target pins on the anchor itself first, then other placed macro members.
                    anchor_targets = [
                        p for grp, _w in intra_group for p in grp[1:] if pb.pins[p][0] == owner_root
                    ]
                    other_targets = [
                        p for grp, _w in intra_group for p in grp[1:] if pb.pins[p][0] != owner_root
                    ]
                    # For output caps that connect to the inductor (and GND on anchor), seed beside
                    # whichever intra-macro pin has highest affinity weight first.
                    seed_targets = anchor_targets or other_targets
                    if role_i in ("regulator_output_cap", "regulator_input_cap") and other_targets:
                        seed_targets = list(dict.fromkeys(anchor_targets + other_targets))
                    src_pin = intra_group[0][0][0]
                    candidates = []
                    for pin in seed_targets:
                        tgt_idx = pb.pins[pin][0]
                        x, y = pad_at(pin, poses[tgt_idx])
                        target_box = rotated_box(pb.parts[tgt_idx][:4], poses[tgt_idx][:2], poses[tgt_idx][2] * 90)
                        for r in range(4):
                            a, b, c, d = rotated_box(pb.parts[i][:4], (0, 0), r * 90)
                            sx, sy = pad_at(src_pin, (0, 0, r))
                            for shift in shifts:
                                candidates.extend((px, py, r) for px, py in (
                                    (target_box[0] - c - gap_mm, y - sy + shift),
                                    (target_box[2] - a + gap_mm, y - sy + shift),
                                    (x - sx + shift, target_box[1] - d - gap_mm),
                                    (x - sx + shift, target_box[3] - b + gap_mm),
                                ))
                    if not candidates:
                        continue
                    sw_pts = inductor_pts if role_i == "converter_control" else ()

                    def cost(pose, ig=intra_group, mboxes=macro_boxes, part_idx=i, sw_pts=sw_pts):
                        wire = sum(
                            weight * min(math.dist(pad_at(pins[0], pose), pad_at(pin, poses[pb.pins[pin][0]]))
                                         for pin in pins[1:])
                            for pins, weight in ig
                        )
                        sw_pen = 0.0
                        if sw_pts:
                            min_sw = min(math.hypot(pose[0] - sx0, pose[1] - sy0) for sx0, sy0 in sw_pts)
                            sw_pen = 3.0 * max(0.0, 4.5 - min_sw)
                        bx0, by0, bx1, by1 = world_boxes(part_idx, pose)[0]
                        overlap = 0.0
                        for ox0, oy0, ox1, oy1 in mboxes:
                            ix = min(bx1, ox1) - max(bx0, ox0)
                            iy = min(by1, oy1) - max(by0, oy0)
                            if ix > 0 and iy > 0:
                                overlap += ix * iy
                        return wire + sw_pen + 1e4 * overlap

                    poses[i] = min(candidates, key=cost)
                    macro_placed.add(i)
                    macro_boxes.extend(world_boxes(i, poses[i]))
                    if role_i == "converter_inductor":
                        inductor_pts.append((poses[i][0], poses[i][1]))
                    rem.remove(i)
                    ordered.append(i)
                    if groups is not None:
                        groups.setdefault(owner_root, []).append(i)
                    progressed = True
                if not progressed:
                    break
        return poses, sorted(anchors | set(ordered)), len(ordered)

    placed_boxes: dict[int, list[tuple[float, float, float, float]]] = {0: [], 1: []}
    for k in sorted(placed):
        placed_boxes[int(pb.parts[k][4])].extend(world_boxes(k, poses[k]))

    ordered = []
    pending = {index for index, roots in owners.items() if len(roots) == 1 and index not in placed}
    while pending:
        ready = [i for i in sorted(pending) if all(pb.pins[p][0] in placed for group, _ in links[i] for p in group[1:])]
        if not ready:
            break
        for i in ready:
            group = links[i]
            side_i = int(pb.parts[i][4])
            owner_root = next(iter(owners[i]))
            _, *target_pins = group[0][0]
            candidates = []
            for pin in target_pins:
                root = pb.pins[pin][0]
                x, y = pad_at(pin, poses[root])
                target_box = rotated_box(pb.parts[root][:4], poses[root][:2], poses[root][2] * 90)
                for r in range(4):
                    a, b, c, d = rotated_box(pb.parts[i][:4], (0, 0), r * 90)
                    # Seed beside the target's box with stepped lateral slots so parallel peers do not stack.
                    sx, sy = pad_at(group[0][0][0], (0, 0, r))
                    for shift in shifts:
                        candidates.extend((px, py, r) for px, py in (
                            (target_box[0] - c - gap_mm, y - sy + shift),
                            (target_box[2] - a + gap_mm, y - sy + shift),
                            (x - sx + shift, target_box[1] - d - gap_mm),
                            (x - sx + shift, target_box[3] - b + gap_mm),
                        ))

            def cost(pose, group=group, side_boxes=placed_boxes[side_i], part_idx=i):
                wire = sum(weight * min(math.dist(pad_at(pins[0], pose), pad_at(pin, poses[pb.pins[pin][0]]))
                                        for pin in pins[1:]) for pins, weight in group)
                bx0, by0, bx1, by1 = world_boxes(part_idx, pose)[0]
                overlap = 0.0
                for ox0, oy0, ox1, oy1 in side_boxes:
                    ix = min(bx1, ox1) - max(bx0, ox0)
                    iy = min(by1, oy1) - max(by0, oy0)
                    if ix > 0 and iy > 0:
                        overlap += ix * iy
                return wire + 1e4 * overlap

            poses[i] = min(candidates, key=cost)
            placed.add(i)
            placed_boxes[side_i].extend(world_boxes(i, poses[i]))
            pending.remove(i)
            ordered.append(i)
            if groups is not None:
                groups.setdefault(owner_root, []).append(i)
    return poses, sorted(anchors | set(ordered)), len(ordered)
